COMPOSE = docker compose -f local.yml

.PHONY: network env build up down down-v logs config makemigrations migrate seed-db history current downgrade inspect-network psql train reset-limits

network:
	docker network inspect nextgen_local_nw >/dev/null 2>&1 || docker network create nextgen_local_nw

env:
	test -f .envs/.env.local || cp .envs/.env.example .envs/.env.local

build: network env
	$(COMPOSE) up --build -d --remove-orphans

up: network env
	$(COMPOSE) up -d

down:
	$(COMPOSE) down

down-v:
	$(COMPOSE) down -v

logs:
	$(COMPOSE) logs -f $(service)

config:
	$(COMPOSE) config

makemigrations:
	$(COMPOSE) exec -it api alembic revision --autogenerate -m "$(name)"

migrate:
	$(COMPOSE) exec -it api alembic upgrade head

seed-db:
	$(COMPOSE) exec api python -m app.core.management.commands.seed_db

history:
	$(COMPOSE) exec -it api alembic history

current:
	$(COMPOSE) exec -it api alembic current

downgrade:
	$(COMPOSE) exec -it api alembic downgrade $(version)

inspect-network:
	docker network inspect nextgen_local_nw

psql:
	$(COMPOSE) exec -it postgres sh -c 'psql -U "$$POSTGRES_USER" -d "$$POSTGRES_DB"'

train:
	$(COMPOSE) exec celeryworker celery -A app.core.celery_app call train_fraud_detection_model --queue ml_tasks

reset-limits:
	$(COMPOSE) exec redis sh -c 'redis-cli --scan --pattern "ratelimit:*" | xargs -r redis-cli del'
