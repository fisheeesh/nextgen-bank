from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple
from uuid import UUID

import mlflow
import mlflow.sklearn as mlflow_sklearn
import pandas as pd
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...core.ai.enums import AIReviewStatusEnum
from ...core.logging import get_logger
from ...core.ml.config import ml_settings
from ...core.ml.models import MLModel, ModelPrediction, ModelStatusEnum
from ...transactions.models import Transaction

logger = get_logger()


# * fitted models are cached per process so scoring a transaction never reloads from MLflow
_MODEL_CACHE: dict[UUID, Any] = {}


class ModelDeployer:
    def __init__(self, session: AsyncSession):
        self.session = session
        mlflow.set_tracking_uri(ml_settings.MLFLOW_TRACKING_URI)

    def _set_production_alias(self, model: MLModel) -> None:
        if not model.mlflow_run_id:
            return
        try:
            client = mlflow.MlflowClient()
            versions = client.search_model_versions(
                f"name='{ml_settings.MLFLOW_MODEL_REGISTRY_NAME}' and run_id='{model.mlflow_run_id}'"
            )
            if versions:
                client.set_registered_model_alias(
                    ml_settings.MLFLOW_MODEL_REGISTRY_NAME,
                    "production",
                    versions[0].version,
                )
                logger.info(
                    f"Set alias 'production' on {ml_settings.MLFLOW_MODEL_REGISTRY_NAME} v{versions[0].version}"
                )
        except Exception as e:
            logger.warning(f"Failed to update MLflow registry alias: {e}")

    async def deploy_model(self, model_id: UUID) -> MLModel:
        model = await self.session.get(MLModel, model_id)
        if not model:
            raise ValueError(f"Model {model_id} not found")

        if model.status != ModelStatusEnum.READY:
            raise ValueError(
                f"Model {model_id} is not ready for deployment (status: {model.status})"
            )

        try:
            result = await self.session.exec(
                select(MLModel).where(MLModel.status == ModelStatusEnum.DEPLOYED)
            )

            for current_deployed in result.all():
                current_deployed.status = ModelStatusEnum.ARCHIVED
                self.session.add(current_deployed)

            model.status = ModelStatusEnum.DEPLOYED
            model.deployed_at = datetime.now(timezone.utc)
            self.session.add(model)

            await self.session.commit()
            await self.session.refresh(model)

            self._set_production_alias(model)

            logger.info(
                f"Deployed model {model.name} (version {model.version}) to production"
            )

            return model
        except Exception as e:
            logger.error(f"Error deploying model: {e}")
            await self.session.rollback()
            raise

    async def get_deployed_model(self) -> Optional[MLModel]:
        stmt = select(MLModel).where(MLModel.status == ModelStatusEnum.DEPLOYED)

        result = await self.session.exec(stmt)
        return result.first()


class ModelInference:
    def __init__(self, session: AsyncSession):
        self.session = session
        mlflow.set_tracking_uri(ml_settings.MLFLOW_TRACKING_URI)

    def _load_model(self, model_record: MLModel) -> Any:
        if model_record.id not in _MODEL_CACHE:
            _MODEL_CACHE[model_record.id] = mlflow_sklearn.load_model(
                model_record.mlflow_model_uri
            )
        return _MODEL_CACHE[model_record.id]

    async def predict_fraud(
        self, transaction: Transaction
    ) -> Tuple[float, Dict[str, Any]]:
        try:
            deployer = ModelDeployer(self.session)

            model_record = await deployer.get_deployed_model()

            if not model_record:
                logger.warning("No deployed model found, using fallback prediction")
                return await self._fallback_prediction(transaction)

            if not model_record.mlflow_model_uri:
                logger.warning(
                    f"Model {model_record.id} has no MLflow URI, using fallback"
                )
                return await self._fallback_prediction(transaction)

            from .feature_engineering import FeatureExtractor, encode_features

            feature_extractor = FeatureExtractor(self.session)

            features = await feature_extractor.extract_features_for_transaction(
                transaction
            )
            features.pop("transaction_id", None)

            try:
                model = self._load_model(model_record)

                feature_df = encode_features(pd.DataFrame([features]))
                feature_df = feature_df.reindex(
                    columns=list(model.feature_names_in_), fill_value=0
                )

                fraud_probability = float(model.predict_proba(feature_df)[0, 1])

                feature_importance = {}

                if hasattr(model, "feature_importances_"):
                    for feature_name, importance in zip(
                        model.feature_names_in_, model.feature_importances_
                    ):
                        contribution = float(importance) * float(
                            feature_df[str(feature_name)].iloc[0]
                        )
                        if contribution > 0:
                            feature_importance[str(feature_name)] = round(contribution, 6)

                top_features = dict(
                    sorted(
                        feature_importance.items(), key=lambda x: x[1], reverse=True
                    )[:10]
                )
            except Exception as e:
                logger.error(f"Error loading or using MLflow model: {e}")

                return await self._fallback_prediction(transaction)

            prediction = ModelPrediction(
                transaction_id=transaction.id,
                model_id=model_record.id,
                prediction_score=fraud_probability,
                input_features=features,
                mlflow_run_id=model_record.mlflow_run_id,
            )

            self.session.add(prediction)
            await self.session.commit()

            prediction_details = {
                "model_name": model_record.name,
                "model_version": model_record.version,
                "model_id": str(model_record.id),
                "prediction_time": datetime.now(timezone.utc).isoformat(),
                "mlflow_run_id": model_record.mlflow_run_id,
                "risk_factors": top_features,
            }

            return fraud_probability, prediction_details
        except Exception as e:
            logger.error(f"Error during fraud prediction: {e}")
            return await self._fallback_prediction(transaction)

    async def _fallback_prediction(
        self, transaction: Transaction
    ) -> Tuple[float, Dict[str, Any]]:

        amount = float(transaction.amount)

        if amount > 10000:
            fraud_probability = 0.7
        elif amount > 5000:
            fraud_probability = 0.5
        elif amount > 1000:
            fraud_probability = 0.3
        else:
            fraud_probability = 0.1

        risk_factors = {"amount": amount}

        hour = transaction.created_at.hour

        is_business_hours = 9 <= hour <= 17

        risk_factors["outside_business_hours"] = 0 if is_business_hours else 0.2

        if hour < 6 or hour > 22:
            fraud_probability += 0.1
            risk_factors["late_night_transaction"] = 0.1

        fraud_probability = min(0.9, fraud_probability)

        return fraud_probability, {
            "model_name": "fallback_heuristic",
            "model_version": "v1",
            "prediction_time": datetime.now(timezone.utc).isoformat(),
            "is_fallback": True,
            "risk_factors": risk_factors,
        }


async def update_transaction_risk(
    transaction: Transaction,
    fraud_probability: float,
    risk_threshold: float,
    prediction_details: Dict[str, Any],
    session: AsyncSession,
) -> Transaction:

    if transaction.transaction_metadata is None:
        transaction.transaction_metadata = {}

    transaction.transaction_metadata["risk_assessment"] = {
        "score": fraud_probability,
        "threshold": risk_threshold,
        "is_high_risk": fraud_probability >= risk_threshold,
        "assessed_at": datetime.now(timezone.utc).isoformat(),
        "model_details": {
            "name": prediction_details.get("model_name", "unknown"),
            "version": prediction_details.get("model_version", "unknown"),
            "id": prediction_details.get("model_id", "unknown"),
            "mlflow_run_id": prediction_details.get("mlflow_run_id", None),
        },
    }

    if fraud_probability >= risk_threshold:
        transaction.ai_review_status = AIReviewStatusEnum.FLAGGED
    else:
        transaction.ai_review_status = AIReviewStatusEnum.CLEARED

    session.add(transaction)
    await session.commit()
    await session.refresh(transaction)

    return transaction
