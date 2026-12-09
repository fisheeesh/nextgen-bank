<img src="docs/assets/banner.png" alt="NextGen Bank: modern banking API, every transfer scored by AI before it moves" width="100%" />

# NextGen Bank

<p>
  <img src="https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white" alt="Python 3.13" />
  <img src="https://img.shields.io/badge/FastAPI-0.138-009688?logo=fastapi&logoColor=white" alt="FastAPI" />
  <img src="https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white" alt="PostgreSQL 16" />
  <img src="https://img.shields.io/badge/Celery-5.3-37814A?logo=celery&logoColor=white" alt="Celery" />
  <img src="https://img.shields.io/badge/scikit--learn-1.6-F7931E?logo=scikitlearn&logoColor=white" alt="scikit-learn" />
  <img src="https://img.shields.io/badge/MLflow-3.14-0194E2?logo=mlflow&logoColor=white" alt="MLflow" />
  <img src="https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white" alt="Docker Compose" />
</p>

NextGen Bank is a production-style banking REST API built with FastAPI. Customers open multi-currency accounts, move money with OTP-protected transfers, issue virtual cards and download PDF statements. Tellers and account executives run the branch side: deposits, cash withdrawals, KYC approval and card activation.

Every transfer and withdrawal is scored by a **Gradient Boosting fraud model** before any money moves. High-risk payments are held for an account executive, and every verdict becomes a training label. Celery retrains, evaluates and redeploys the model on a schedule, with every run tracked in MLflow.

## Table of contents

- [Highlights](#highlights)
- [AI fraud detection](#ai-fraud-detection)
- [Architecture](#architecture)
- [Tech stack](#tech-stack)
- [How a transfer works](#how-a-transfer-works)
- [Security and reliability](#security-and-reliability)
- [Roles](#roles)
- [API overview](#api-overview)
- [Getting started](#getting-started)
- [Postman collection](#postman-collection)
- [Training and deploying the model](#training-and-deploying-the-model)
- [Background jobs](#background-jobs)
- [Project structure](#project-structure)
- [Make commands](#make-commands)
- [Configuration](#configuration)
- [Production deployment](#production-deployment)
- [Screenshots](#screenshots)

## Highlights

- **AI fraud scoring on every payment.** 60+ features per transaction feed a scikit-learn Gradient Boosting classifier served from the MLflow model registry. A score of 0.7 or higher holds the payment for human review.
- **Closed learning loop.** Analyst verdicts become labels, Celery beat retrains daily and weekly, evaluates against confirmed fraud, and auto-deploys a new model only when it beats the current one.
- **Banking core.** Multi-currency accounts (USD, EUR, GBP, KES, THB) with Luhn-checked 16-digit numbers, FX transfers with a 0.5% fee, deposits, cash withdrawals, statements and virtual Visa cards.
- **Two-step authentication.** argon2 password hashing, email OTP login, account lockout after 3 failed attempts, and JWTs in httpOnly cookies.
- **Money safety.** `NUMERIC(18,2)` balances, `SELECT ... FOR UPDATE` row locks taken in a fixed order, idempotency keys on every money-moving request, and per-transfer OTPs stored as HMACs.
- **Role-based access.** Customer, teller, account executive, branch manager and super admin, enforced on the server.
- **Async by design.** Emails, image uploads, PDF generation and model training run on Celery workers backed by RabbitMQ and Redis.
- **Operational polish.** Per-route Redis rate limits with a violation log, startup and runtime health checks, structured logs, Traefik routing with TLS, and OpenAPI docs in Swagger, ReDoc and Scalar.
- **Ready to try.** One `make build` brings up 10 containers, `make seed-db` loads demo data with realistic fraud patterns, and the Postman collection walks every role end to end (111 passing assertions).

## AI fraud detection

| Stage | What happens | Code |
| --- | --- | --- |
| Feature extraction | 60+ features per transaction: amount, hour and weekday, late-night and month-end flags, sender and receiver account stats, the sender's 90-day history, 1h / 1d / 7d / 30d velocity, transaction type and currency mix. Account history is cut off at the transaction time, so training never sees the future. | [`feature_engineering.py`](backend/app/core/ml/feature_engineering.py) |
| Model | scikit-learn `GradientBoostingClassifier` (100 trees, depth 3 by default) trained on a stratified 80/20 split. Training reports ROC AUC, precision, recall, F1 and the confusion matrix. | [`training.py`](backend/app/core/ml/training.py) |
| Tracking | Each training run logs its parameters, metrics, feature importances, dataset and model to MLflow, and registers a new version of `fraud_detection_models`. | [`training.py`](backend/app/core/ml/training.py) |
| Serving | The deployed model is loaded once per worker process and cached. Live features go through the same encoder used in training, and every prediction is stored with its inputs. | [`deployment.py`](backend/app/core/ml/deployment.py) |
| Decision | A score of 0.7 or higher marks the transaction FLAGGED and holds the money. Below that, the customer gets a transfer OTP. If no model is deployed yet, a heuristic on amount and hour takes over. | [`service.py`](backend/app/core/ai/service.py) |
| Review | An account executive confirms fraud or clears the payment, optionally approving it. A fraud verdict can never be approved. | [`transaction.py`](backend/app/api/services/transaction.py) |
| Evaluation | Live predictions are compared with **confirmed analyst verdicts**, not with the model's own flags. | [`evaluation.py`](backend/app/core/ml/evaluation.py) |
| Deployment | Manual via `POST /ml/deploy`, or the weekly auto-deploy: the best READY model with AUC of at least 0.85 replaces the current one only if it scores higher. The registry alias `production` follows the deployed version. | [`tasks/ml.py`](backend/app/core/tasks/ml.py) |

```mermaid
flowchart LR
    TX[New transfer or withdrawal] --> FE[Feature extraction]
    FE --> GB[Gradient Boosting model]
    REG[(MLflow model registry)] -- deployed version --> GB
    GB --> SC{Risk score}
    SC -- below 0.7 --> OTP[Email OTP, then settle]
    SC -- 0.7 or higher --> HOLD[Hold and flag]
    HOLD --> REV[Account executive review]
    REV -- verdicts become labels --> TRAIN[Scheduled training]
    TRAIN --> REG
```

The seed script generates about 1,000 normal transactions plus 40 fraud cases with realistic patterns: large late-night transfers sent in quick bursts. On that data the model reaches a ROC AUC of about 0.99. The strongest learned signals are the late-night flag and the hour of day. Precision and recall vary between seeds because the test split holds only a handful of fraud cases.

The rule-based scorer that came before the model is still in [`transaction_analyzer.py`](backend/app/core/ai/transaction_analyzer.py). The notes in [`docs/fraud-detection`](docs/fraud-detection) explain both approaches and why the project moved to machine learning.

## Architecture

![NextGen Bank architecture](docs/architecture/nextgen-bank-architecture.png)

The diagram source is [`nextgen-bank-architecture.excalidraw`](docs/architecture/nextgen-bank-architecture.excalidraw). Open it at [excalidraw.com](https://excalidraw.com) to edit it.

| Component | Role |
| --- | --- |
| Traefik v3 | Reverse proxy, Docker label routing, health checks, Let's Encrypt TLS in production |
| FastAPI | REST API: routes, services and async SQLModel sessions |
| PostgreSQL 16 | Users, accounts, transactions, risk scores, ML models and predictions, idempotency keys, rate-limit logs |
| RabbitMQ | Celery broker with two queues: `nextgen_tasks` and `ml_tasks` |
| Redis | Celery results, rate-limit counters, generated PDF statements |
| Celery workers and beat | Emails, Cloudinary uploads, PDF statements, model training, evaluation and auto-deploy |
| MLflow | Experiment tracking, model registry, artifacts |
| Flower | Celery task monitoring |
| Mailpit / Mailgun | Local test inbox / production SMTP |
| Cloudinary | Profile, ID and signature images |

## Tech stack

| Area | Tools |
| --- | --- |
| API | Python 3.13, FastAPI, Pydantic v2, SQLModel, SQLAlchemy 2 (async), asyncpg |
| Data | PostgreSQL 16, Alembic migrations, Redis 7 |
| Async | Celery 5, RabbitMQ 3.13, Flower |
| Machine learning | scikit-learn, pandas, NumPy, MLflow 3, matplotlib |
| Security | argon2-cffi, PyJWT, httpOnly cookies, HMAC-SHA256 OTPs |
| Documents and media | reportlab (PDF statements), Pillow, Cloudinary |
| Email | fastapi-mail, Jinja2 templates, Mailpit, Mailgun |
| Infrastructure | Docker, Docker Compose, Traefik v3, Gunicorn and Uvicorn workers, DigitalOcean |
| Observability | loguru, health checks, MLflow UI, Flower |

## How a transfer works

```mermaid
sequenceDiagram
    autonumber
    actor C as Customer
    participant API as FastAPI
    participant AI as Fraud model
    participant DB as PostgreSQL
    participant W as Celery worker
    participant M as Mail server
    C->>API: POST /bank-account/transfer/initiate (Idempotency-Key)
    API->>DB: Check owner, security answer, balance, FX rate
    API->>AI: Extract features and score
    AI-->>API: Risk score
    alt score of 0.7 or higher
        API->>DB: Mark FLAGGED and hold
        API-->>C: 400 flagged, with the risk factors
    else score below 0.7
        API->>DB: Store the HMAC of a transfer OTP
        API->>W: Queue the OTP email
        W->>M: Send OTP
        API-->>C: 202 pending, with the reference
        C->>API: POST /bank-account/transfer/complete (reference, OTP)
        API->>DB: Lock both accounts in id order, move the money
        API-->>C: 200 completed
        API->>W: Queue alerts to sender and receiver
    end
```

## Security and reliability

| Concern | Implementation |
| --- | --- |
| Passwords | argon2 hashing; reset through a signed, short-lived token; the reset response is identical whether or not the account exists |
| Login | Password, then a 6-digit email OTP (`secrets`, compared in constant time); 3 failed attempts lock the account temporarily and send a lockout email |
| Sessions | Access (15 min) and refresh (1 day) JWTs in httpOnly, SameSite=Lax cookies, Secure outside local |
| Transfer approval | Security answer, plus an OTP bound to that single transfer and stored as an HMAC; one wrong OTP fails the transfer |
| Authorization | Role checks on every privileged route; ownership checks on accounts, cards, statements and transfers |
| Concurrency | `SELECT ... FOR UPDATE` on balances, with multi-account locks taken in id order to avoid deadlocks |
| Money | `NUMERIC(18,2)` balances and `Decimal` arithmetic throughout |
| Duplicates | `Idempotency-Key` on withdrawals, transfers and card top-ups; replays return the stored response |
| Abuse | Redis rate limits per route and per user or IP (for example 3 registrations an hour), with `X-RateLimit-*` headers, 429 responses and a violation log |
| Availability | Startup waits for the database, Redis and Celery with backoff; `/health` reports each dependency for Traefik |

## Roles

| Role | Can do |
| --- | --- |
| Customer | Register, KYC profile, next of kin, open accounts, transfers, history, statements, virtual cards |
| Teller | Cash deposits and withdrawals |
| Account executive | Activate accounts and cards, review flagged transactions, view risk history |
| Branch manager | List all customer profiles |
| Super admin | Train, evaluate, deploy and auto-deploy fraud models |

## API overview

There are 46 endpoints under `/api/v1`. Interactive docs are at `/api/v1/docs` (Swagger), `/api/v1/redoc` and `/scalar`.

| Group | Endpoints |
| --- | --- |
| Auth | `POST /auth/register`, `GET /auth/activate/{token}`, `POST /auth/resend-activation-link`, `POST /auth/login/request-otp`, `POST /auth/login/verify-otp`, `POST /auth/refresh`, `POST /auth/logout`, `POST /auth/request-password-reset`, `POST /auth/reset-password/{token}` |
| Profile | `POST /profile/create`, `GET /profile/me`, `PATCH /profile/update`, `POST /profile/upload/{image_type}`, `GET /profile/upload/{task_id}/status`, `GET /profile/all` |
| Next of kin | `POST /next-of-kin/create`, `GET /next-of-kin/all`, `PATCH /next-of-kin/{id}`, `DELETE /next-of-kin/{id}` |
| Bank accounts | `POST /bank-account/create`, `GET /bank-account/all`, `PATCH /bank-account/{id}/activate`, `POST /bank-account/deposit`, `POST /bank-account/withdraw`, `POST /bank-account/transfer/initiate`, `POST /bank-account/transfer/complete`, `GET /transactions/history`, `POST /bank-account/statement/generate`, `GET /bank-account/statement/{id}` |
| Virtual cards | `POST /virtual-card/create`, `PATCH /virtual-card/{id}/activate`, `POST /virtual-card/{id}/top-up`, `POST /virtual-card/{id}/block`, `DELETE /virtual-card/{id}` |
| Fraud detection | `GET /transaction/risk-history`, `POST /transaction/{id}/review` |
| Machine learning | `POST /ml/train`, `POST /ml/train/default`, `GET /ml/models`, `GET /ml/models/{id}`, `GET /ml/status`, `POST /ml/evaluate`, `POST /ml/deploy`, `POST /ml/auto-deploy` |
| System | `GET /health`, `GET /api/v1/home/` |

## Getting started

You need Docker with Compose v2, GNU Make and Git, plus about 4 GB of free memory for the 10 containers.

1. Clone the repository.

   ```bash
   git clone https://github.com/fisheeesh/nextgen-bank.git
   cd nextgen-bank
   ```

2. Build and start the stack. This creates the `nextgen_local_nw` Docker network and copies `.envs/.env.example` to `.envs/.env.local` if it doesn't exist yet. The API container applies the migrations on start.

   ```bash
   make build
   ```

3. Load the demo data: 20 users across all roles, about 30 accounts and 1,040 transactions including the fraud patterns.

   ```bash
   make seed-db
   ```

4. Check it is up.

   ```bash
   curl http://localhost:18000/health
   ```

5. Open the tools.

   | Service | URL |
   | --- | --- |
   | API (direct) | http://localhost:18000/api/v1 |
   | API (through Traefik) | http://api.localhost:18080/api/v1 |
   | Swagger / ReDoc / Scalar | http://localhost:18000/api/v1/docs, http://localhost:18000/api/v1/redoc, http://localhost:18000/scalar |
   | Mailpit (all emails, including OTPs) | http://localhost:18025 |
   | MLflow | http://localhost:4000 |
   | Flower (admin / admin) | http://localhost:15555 |
   | RabbitMQ management (guest / guest) | http://localhost:15673 |
   | Traefik dashboard | http://localhost:18081 |

6. Log in as a seeded user. Every password is `password123` and every security answer is `test answer`.

   | Role | Email |
   | --- | --- |
   | Super admin | user1@example.com |
   | Account executive | user2@example.com |
   | Teller | user3@example.com |
   | Customers | user4@example.com to user20@example.com |

   Call `POST /api/v1/auth/login/request-otp`, read the OTP in Mailpit, then call `POST /api/v1/auth/login/verify-otp`. The response sets the auth cookies.

Profile and ID image uploads also need free [Cloudinary](https://cloudinary.com) keys in `.envs/.env.local`. Everything else works with the defaults.

## Postman collection

[`docs/postman`](docs/postman) has a ready-to-import collection, a local environment and a zip of both: [`nextgen-bank-postman.zip`](docs/postman/nextgen-bank-postman.zip).

The 80 requests are grouped into folders that tell one story across five roles:

1. Health and docs
2. Onboarding of a new customer: register, activation link, OTP login, KYC profile, next of kin, account
3. KYC approval by an account executive
4. Teller deposits and an idempotent cash withdrawal
5. An OTP-protected FX transfer, history and a PDF statement
6. Virtual cards and a large transfer scored by the AI
7. Card activation and the fraud review queue
8. Card top-up and block
9. Training, deploying and evaluating the model as super admin
10. Token refresh, logout and password reset

Requests that need an OTP or a link read it from the Mailpit API, so the whole collection runs hands-free.

```bash
make reset-limits
postman collection run docs/postman/NextGen-Bank.postman_collection.json \
  -e docs/postman/NextGen-Bank.local.postman_environment.json \
  -i "01 Health and docs" -i "02 Onboarding: new customer" -i "03 Account executive: KYC approval" \
  -i "04 Teller desk: cash in and out" -i "05 Transfers: OTP-protected money movement" \
  -i "06 Virtual cards and the AI fraud check" -i "07 Account executive: cards and fraud review" \
  -i "08 Customer: card operations" -i "09 Machine learning: super admin" -i "10 Session and password"
```

On a freshly seeded database this run passes all 111 assertions. `make reset-limits` clears the rate-limit counters, since registration is capped at 3 an hour.

## Training and deploying the model

```bash
# queue a training run on the ml_tasks queue
make train
```

You can also do it through the API as the super admin:

- `POST /api/v1/ml/train` with `{"run_async": false}` returns the metrics straight away.
- `POST /api/v1/ml/deploy` with `{"model_id": "..."}` puts a model into service.
- `POST /api/v1/ml/evaluate` compares live predictions with analyst verdicts.

Runs, metrics, feature importances and registered versions appear in MLflow at http://localhost:4000. Until a model is deployed, transactions are scored by the heuristic fallback.

## Background jobs

| Schedule (UTC) | Task | Queue |
| --- | --- | --- |
| Daily 02:00 | `train_fraud_detection_model` on the last 90 days | `ml_tasks` |
| Sunday 03:00 | `train_fraud_detection_model` on 180 days with 200 trees at learning rate 0.05 | `ml_tasks` |
| Daily 06:00 | `evaluate_fraud_model_performance` for the deployed model over the last 7 days | `ml_tasks` |
| Monday 08:00 | `auto_deploy_best_model` with an AUC threshold of 0.85 | `ml_tasks` |
| On demand | `send_email_task`, `upload_profile_image_task`, `generate_statement_pdf` | `nextgen_tasks` |

## Project structure

```text
.
├── .envs/                      # env templates (.env.example, .env.production.example)
├── backend/
│   ├── app/
│   │   ├── api/
│   │   │   ├── routes/         # one file per endpoint, grouped by domain
│   │   │   └── services/       # business logic per domain
│   │   ├── auth/               # user model, schemas, JWT, OTP and password helpers
│   │   ├── bank_account/       # accounts, Luhn account numbers, FX rates
│   │   ├── transactions/       # transactions and idempotency keys
│   │   ├── virtual_card/       # cards, CVV hashing
│   │   ├── user_profile/       # KYC profile
│   │   ├── next_of_kin/
│   │   ├── core/
│   │   │   ├── ai/             # risk scoring service and rule-based analyzer
│   │   │   ├── ml/             # features, training, evaluation, deployment
│   │   │   ├── tasks/          # Celery tasks (email, uploads, statements, ML)
│   │   │   ├── rate_limit/     # Redis rate-limit middleware
│   │   │   ├── emails/         # templates and mail config
│   │   │   ├── management/     # seed command
│   │   │   ├── config.py, db.py, health.py, celery_app.py, logging.py
│   │   └── main.py             # FastAPI app, lifespan, health route
│   ├── docker/                 # local and production Dockerfiles and start scripts
│   ├── migrations/             # Alembic migrations
│   ├── alembic.ini
│   └── requirements.txt
├── docs/
│   ├── architecture/           # Excalidraw source, PNG and SVG
│   ├── assets/                 # banner and the HTML source of the share image
│   ├── fraud-detection/        # design notes on the rule-based and ML approaches
│   ├── postman/                # collection, environment, zip
│   └── screenshots/
├── scripts/deploy.sh           # production deploy to a DigitalOcean droplet
├── local.yml                   # local Docker Compose stack
├── production.yml              # production Docker Compose stack
└── Makefile
```

## Make commands

| Command | What it does |
| --- | --- |
| `make build` | Create the network and local env file, then build and start the stack |
| `make up` / `make down` / `make down-v` | Start, stop, or stop and delete volumes |
| `make logs service=api` | Follow the logs of one service |
| `make seed-db` | Load the demo users, accounts and transactions |
| `make makemigrations name="message"` | Autogenerate an Alembic migration |
| `make migrate` / `make history` / `make current` / `make downgrade version=-1` | Alembic helpers |
| `make train` | Queue a model training task |
| `make reset-limits` | Clear the Redis rate-limit counters |
| `make psql` | Open psql in the database container |

## Configuration

All settings come from environment variables:

- [`.envs/.env.example`](.envs/.env.example) documents every local setting.
- [`.envs/.env.production.example`](.envs/.env.production.example) is the production template.
- Real `.env` files are git-ignored.

| Variable | Purpose |
| --- | --- |
| `ENVIRONMENT` | `local` shortens OTP and token lifetimes and allows non-Secure cookies; `production` is strict |
| `JWT_SECRET_KEY`, `SIGNING_KEY` | Signing keys: activation and reset tokens, and session tokens plus OTP HMACs |
| `DATABASE_URL`, `POSTGRES_*` | Database connection |
| `SMTP_HOST`, `SMTP_PORT` / `MAILGUN_SMTP_*` | Mailpit locally, Mailgun in production |
| `REDIS_*`, `RABBITMQ_*`, `CELERY_*` | Cache, broker and Flower credentials |
| `CLOUDINARY_*` | Image uploads |
| `BANK_CODE`, `BANK_BRANCH_CODE`, `CURRENCY_CODE_*` | Account number generation |
| `MLFLOW_TRACKING_URI`, `MLFLOW_UI_URL`, `MLFLOW_*` | MLflow server, UI links, experiment and registry names |

## Production deployment

`production.yml` runs the same services behind Traefik with HTTP to HTTPS redirects and Let's Encrypt certificates. Only ports 80 and 443 are published. The API runs on Gunicorn with 4 Uvicorn workers.

1. Point DNS records for the API, MLflow, Flower and RabbitMQ hosts at the server. Update the `Host(...)` rules in `production.yml` if your domain differs from `api.syp.dev`.
2. Copy `.envs/.env.production.example` to `.envs/.env.production` and fill in real secrets. It stays on your machine and is never committed.
3. Deploy to the droplet. The script archives `main`, uploads it with the env file, and runs `docker compose up --build -d` in `/opt/nextgen-bank` under the stable project name `nextgen-bank`, so volumes and data survive redeploys.

   ```bash
   DIGITAL_OCEAN_IP_ADDRESS=<server-ip> ./scripts/deploy.sh
   ```

4. Migrations run automatically when the API container starts.

## Screenshots

| Scalar API reference | MLflow training run | Transfer OTP in Mailpit |
| --- | --- | --- |
| ![Scalar API reference](docs/screenshots/scalar-api-docs.png) | ![MLflow training run](docs/screenshots/mlflow-training-run.png) | ![Transfer OTP email](docs/screenshots/mailpit-transfer-otp.png) |

The banner is a snapshot of the share image in [`docs/assets/og.png`](docs/assets/og.png), built from [`docs/assets/og/card.html`](docs/assets/og/card.html). Regenerate it after changing that image.
