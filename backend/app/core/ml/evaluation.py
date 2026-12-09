from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from uuid import UUID

import mlflow
from sqlmodel import desc, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..ai.enums import AIReviewStatusEnum
from ..logging import get_logger
from .config import ml_settings
from .models import MLModel, ModelPrediction
from ...transactions.models import Transaction

logger = get_logger()

mlflow.set_tracking_uri(ml_settings.MLFLOW_TRACKING_URI)


class ModelEvaluator:
    def __init__(self, session: AsyncSession):
        self.session = session

        try:
            experiment = mlflow.get_experiment_by_name("model_comparisons")
            if experiment:
                self.experiment_id = experiment.experiment_id
            else:
                self.experiment_id = mlflow.create_experiment("model_comparisons")
        except Exception as e:
            logger.error(f"Failed to setup MLflow experiment: {e}")
            self.experiment_id = None

    async def _calculate_auc(self, predictions, actuals):
        try:
            from sklearn.metrics import roc_auc_score

            if len(set(actuals)) < 2:
                logger.warning("Cannot calculate the AUC with less than 2 classes")
                return 0.5
            return float(roc_auc_score(actuals, predictions))
        except ImportError:
            logger.warning(
                "scikit-learn not available, using approcimate AUC calculation"
            )

            n_pos = sum(actuals)
            n_neg = len(actuals) - n_pos

            if n_pos == 0 or n_neg == 0:
                return 0.5

            paired = sorted(zip(predictions, actuals), key=lambda x: x[0], reverse=True)

            ranks = [i + 1 for i in range(len(paired)) if paired[i][1] == 1]

            return (sum(ranks) - n_pos * (n_pos + 1) / 2) / (n_pos * n_neg)

    async def _calculate_recall(self, predictions, acutals):
        true_positive = sum(
            1 for p, a in zip(predictions, acutals) if p >= 0.5 and a == 1
        )
        actual_positives = sum(acutals)

        if actual_positives == 0:
            return 0.0

        return true_positive / actual_positives

    async def _calculate_f1(self, predictions, acutals):
        precision = await self._calculate_precision(predictions, acutals)

        recall = await self._calculate_recall(predictions, acutals)

        if precision + recall == 0:
            return 0.0

        return 2 * precision * recall / (precision + recall)

    async def _calculate_precision(self, predictions, actuals):
        predicted_positive = sum(1 for p in predictions if p >= 0.5)

        if predicted_positive == 0:
            return 0.0

        true_positives = sum(
            1 for p, a in zip(predictions, actuals) if p >= 0.5 and a == 1
        )

        return true_positives / predicted_positive

    async def _generate_confusion_matric(self, predictions, actuals):
        return {
            "true_positives": sum(
                1 for p, a in zip(predictions, actuals) if p >= 0.5 and a == 1
            ),
            "false_positives": sum(
                1 for p, a in zip(predictions, actuals) if p >= 0.5 and a == 0
            ),
            "true_negatives": sum(
                1 for p, a in zip(predictions, actuals) if p < 0.5 and a == 0
            ),
            "false_negatives": sum(
                1 for p, a in zip(predictions, actuals) if p < 0.5 and a == 1
            ),
        }

    async def evaluate_model_performance(
        self,
        model_id: UUID,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
    ) -> dict[str, Any]:
        try:
            model = await self.session.get(MLModel, model_id)

            if not model:
                raise ValueError(f"Model {model_id} not found")

            if not end_date:
                end_date = datetime.now(timezone.utc)
            if not start_date:
                start_date = end_date - timedelta(days=30)

            query = select(ModelPrediction).where(
                ModelPrediction.model_id == model_id,
                ModelPrediction.prediction_timestamp >= start_date,
                ModelPrediction.prediction_timestamp <= end_date,
            )

            result = await self.session.exec(query)

            predictions = result.all()

            transaction_ids = [p.transaction_id for p in predictions]

            if not transaction_ids:
                logger.warning(
                    f"No predictions found for model {model_id} in the specificed time period"
                )

                return {
                    "model_id": str(model_id),
                    "model_name": model.name,
                    "model_version": model.version,
                    "evaluation_period": {
                        "start": start_date.isoformat(),
                        "end": end_date.isoformat(),
                    },
                    "metrics": {
                        "total_predictions": 0,
                        "error": "No predictions found in the specified time period",
                    },
                }

            tx_result = await self.session.exec(
                select(Transaction).where(Transaction.id.in_(transaction_ids))  # type: ignore[attr-defined]
            )

            # ! ground truth is the analyst verdict, a FLAGGED status is only the model's own guess
            transaction_status_map = {
                t.id: (t.ai_review_status == AIReviewStatusEnum.CONFIRMED_FRAUD)
                for t in tx_result.all()
            }

            prediction_scores = [
                p.prediction_score
                for p in predictions
                if p.transaction_id in transaction_status_map
            ]

            actual_labels = [
                1 if transaction_status_map.get(p.transaction_id, False) else 0
                for p in predictions
                if p.transaction_id in transaction_status_map
            ]

            metrics = {
                "auc": await self._calculate_auc(prediction_scores, actual_labels),
                "precision": await self._calculate_precision(
                    prediction_scores, actual_labels
                ),
                "recall": await self._calculate_recall(
                    prediction_scores, actual_labels
                ),
                "f1": await self._calculate_f1(prediction_scores, actual_labels),
                "total_predictions": len(predictions),
                "confusion_matrix": await self._generate_confusion_matric(
                    prediction_scores, actual_labels
                ),
            }

            if model.mlflow_run_id:
                try:
                    with mlflow.start_run(run_id=model.mlflow_run_id):
                        mlflow.set_tags(
                            {
                                "last_evaluation_start": start_date.isoformat(),
                                "last_evaluation_end": end_date.isoformat(),
                            }
                        )
                        mlflow.log_metrics(
                            {
                                f"eval_{name}": float(value)
                                for name, value in metrics.items()
                                if isinstance(value, (int, float))
                            }
                        )
                        mlflow.log_dict(
                            metrics["confusion_matrix"], "evaluation/confusion_matrix.json"
                        )
                except Exception as e:
                    logger.warning(f"Failed to log evaluation to MLflow: {e}")

            return {
                "model_id": str(model_id),
                "model_name": model.name,
                "model_version": model.version,
                "evaluation_period": {
                    "start": start_date.isoformat(),
                    "end": end_date.isoformat(),
                },
                "metrics": metrics,
            }
        except Exception as e:
            logger.error(f"Error evaluating model performance: {e}")
            raise

    async def get_model_metrics_trend(
        self, model_id: UUID, days: int = 30
    ) -> List[Dict[str, Any]]:
        end_date = datetime.now(timezone.utc)

        start_date = end_date - timedelta(days=days)

        metrics_trend = []

        current_date = start_date

        while current_date <= end_date:
            day_start = current_date.replace(hour=0, minute=0, second=0, microsecond=0)

            day_end = day_start + timedelta(days=1) - timedelta(microseconds=1)

            try:
                daily_metrics = await self.evaluate_model_performance(
                    model_id=model_id, start_date=day_start, end_date=day_end
                )

                if daily_metrics["metrics"]["total_predictions"] > 0:
                    metrics_trend.append(
                        {
                            "date": day_start.strftime("%Y-%m-%d"),
                            "metrics": daily_metrics["metrics"],
                        }
                    )
            except Exception as e:
                logger.error(f"Error getting metrics for {day_start.date(): {e}}")

            current_date += timedelta(days=1)

        return metrics_trend

    async def get_false_positives(
        self,
        model_id: UUID,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        if not end_date:
            end_date = datetime.now(timezone.utc)
        if not start_date:
            start_date = end_date - timedelta(days=30)

        stmt = (
            select(ModelPrediction, Transaction)
            .join(Transaction)
            .where(
                ModelPrediction.transaction_id == Transaction.id,
                ModelPrediction.model_id == model_id,
                ModelPrediction.prediction_timestamp >= start_date,
                ModelPrediction.prediction_timestamp <= end_date,
                ModelPrediction.prediction_score >= 0.5,
                Transaction.ai_review_status == AIReviewStatusEnum.CLEARED,
            )
            .order_by(desc(ModelPrediction.prediction_score))
            .limit(limit)
        )

        result = await self.session.exec(stmt)

        false_positives = result.all()

        formatted_results = []

        for prediction, tx in false_positives:
            formatted_results.append(
                {
                    "transaction_id": str(tx.id),
                    "reference": tx.reference,
                    "amount": str(tx.amount),
                    "prediction_score": prediction.prediction_score,
                    "transaction_date": tx.created_at.isoformat(),
                    "prediction_date": prediction.prediction_timestamp.isoformat(),
                    "features": prediction.input_features,
                    "metadata": tx.transaction_metadata,
                }
            )

        model = await self.session.get(MLModel, model_id)

        if model and model.mlflow_run_id and formatted_results:
            with mlflow.start_run(run_id=model.mlflow_run_id):
                mlflow.log_metric("false_positive_count", len(formatted_results))

                for i, fp in enumerate(formatted_results[:5]):
                    mlflow.log_metric(f"top_fp_{i + 1}_score", fp["prediction_score"])

                import json

                fp_path = "/tmp/false_postives.json"

                with open(fp_path, "w") as f:
                    json.dump(formatted_results, f)

                mlflow.log_artifact(fp_path, "evaluation/false_postivies")

        return formatted_results

    async def get_false_negatives(
        self,
        model_id: UUID,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        if not end_date:
            end_date = datetime.now(timezone.utc)
        if not start_date:
            start_date = end_date - timedelta(days=30)

        stmt = (
            select(ModelPrediction, Transaction)
            .join(Transaction)
            .where(
                ModelPrediction.transaction_id == Transaction.id,
                ModelPrediction.model_id == model_id,
                ModelPrediction.prediction_timestamp >= start_date,
                ModelPrediction.prediction_timestamp <= end_date,
                ModelPrediction.prediction_score < 0.5,
                Transaction.ai_review_status == AIReviewStatusEnum.CONFIRMED_FRAUD,
            )
            .order_by(desc(ModelPrediction.prediction_score))
            .limit(limit)
        )

        result = await self.session.exec(stmt)

        false_negatives = result.all()

        formatted_results = []

        for prediction, tx in false_negatives:
            formatted_results.append(
                {
                    "transaction_id": str(tx.id),
                    "reference": tx.reference,
                    "amount": str(tx.amount),
                    "prediction_score": prediction.prediction_score,
                    "transaction_date": tx.created_at.isoformat(),
                    "prediction_date": prediction.prediction_timestamp.isoformat(),
                    "features": prediction.input_features,
                    "metadata": tx.transaction_metadata,
                }
            )

        model = await self.session.get(MLModel, model_id)

        if model and model.mlflow_run_id and formatted_results:
            with mlflow.start_run(run_id=model.mlflow_run_id):
                mlflow.log_metric("false_negative_count", len(formatted_results))

                for i, fp in enumerate(formatted_results[:5]):
                    mlflow.log_metric(f"top_fp_{i + 1}_score", fp["prediction_score"])

                import json

                fp_path = "/tmp/false_negatives.json"

                with open(fp_path, "w") as f:
                    json.dump(formatted_results, f)

                mlflow.log_artifact(fp_path, "evaluation/false_negatives")

        return formatted_results

    async def compare_models(
        self,
        models_id: List[UUID],
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        models_metrics = {}

        with mlflow.start_run(
            experiment_id=self.experiment_id, run_name="model_comparison"
        ) as run:
            comparison_run_id = run.info.run_id

            mlflow.log_param("comparison_date", datetime.now(timezone.utc).isoformat())

            mlflow.log_param("models_compared", len(models_id))

            for model_id in models_id:
                try:
                    metrics = await self.evaluate_model_performance(
                        model_id=model_id,
                        start_date=start_date,
                        end_date=end_date,
                    )

                    models_metrics[str(model_id)] = {
                        "name": metrics["model_name"],
                        "version": metrics["model_version"],
                        "metrics": metrics["metrics"],
                    }

                    mlflow.log_metrics(
                        {
                            f"model_{model_id}_auc": metrics["metrics"]["auc"],
                            f"model_{model_id}_precision": metrics["metrics"][
                                "precision"
                            ],
                            f"model_{model_id}_recall": metrics["metrics"]["recall"],
                            f"model_{model_id}_f1": metrics["metrics"]["f1"],
                        }
                    )
                except Exception as e:
                    logger.error(f"Error evluation model {model_id}: {e}")
                    models_metrics[str(model_id)] = {"error": str(e)}

            if len(models_metrics) > 1:
                try:
                    import matplotlib.pyplot as plt
                    import numpy as np

                    metrics_to_plot = ["auc", "precision", "recall", "f1"]

                    model_names = [
                        m["name"] + " " + m["version"]
                        for m in models_metrics.values()
                        if "error" not in m
                    ]

                    plt.figure(figsize=(10, 6))

                    x = np.arange(len(metrics_to_plot))

                    width = 0.8 / len(model_names)

                    for i, (model_id, model_data) in enumerate(models_metrics.items()):
                        if "error" not in model_data:
                            values = [
                                model_data["metrics"].get(m, 0) for m in metrics_to_plot
                            ]
                            plt.bar(
                                x + i * width,
                                values,
                                width,
                                label=model_data["name"] + " " + model_data["version"],
                            )
                    plt.ylabel("Score")
                    plt.title("Model Performance Comparison")

                    plt.xticks(x + width / 2, metrics_to_plot)
                    plt.legend()

                    plt.tight_layout()

                    comparison_plot_path = "/tmp/model_comparison.png"
                    plt.savefig(comparison_plot_path)

                    mlflow.log_artifact(comparison_plot_path, "evaluation/comparison")
                except Exception as e:
                    logger.error(f"Error creating comparsion visualization: {e}")

        return {
            "comparison_run_id": comparison_run_id,
            "comparison_period": {
                "start": start_date.isoformat() if start_date else None,
                "end": end_date.isoformat() if end_date else None,
            },
            "models": models_metrics,
        }
