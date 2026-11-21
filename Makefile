# fleetctl: one entry point for setup, quality gates, infra and the demo.
# Run `make help` to list targets.

PYTHON      ?= python3.12
VENV        := .venv
BIN         := $(VENV)/bin
CHECKOV_IMG := bridgecrew/checkov:3.4.5
TF          := terraform -chdir=infra

# Floci accepts any non-empty credentials. A local .env (gitignored) overrides these defaults.
-include .env
export AWS_ACCESS_KEY_ID     ?= test
export AWS_SECRET_ACCESS_KEY ?= test
export AWS_DEFAULT_REGION    ?= us-east-1
export FLEETCTL_ENDPOINT_URL ?= http://localhost:4566
export FLEETCTL_DEVICE_ENDPOINT_URL ?= http://floci:4566

.DEFAULT_GOAL := help
.PHONY: help venv lock install fmt lint typecheck security test test-integration cov-html docs \
        check floci-up floci-down infra-up infra-down seed seed-updates bootstrap demo package clean

help: ## List targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}'

# ------------------------------------------------------------------ environment (pip only)
venv: ## Create .venv with pip-tools
	$(PYTHON) -m venv $(VENV)
	$(BIN)/python -m pip install --quiet --upgrade pip pip-tools

lock: ## Re-compile hashed requirement pins from pyproject.toml / requirements/dev.in
	$(BIN)/pip-compile --quiet --generate-hashes --allow-unsafe --strip-extras \
		-o requirements/base.txt pyproject.toml
	$(BIN)/pip-compile --quiet --generate-hashes --allow-unsafe --strip-extras \
		-o requirements/dev.txt requirements/dev.in

install: ## Sync .venv to the lock files exactly, then install fleetctl (editable)
	$(BIN)/pip-sync requirements/base.txt requirements/dev.txt
	$(BIN)/pip install --quiet --no-deps --no-build-isolation -e .

# ------------------------------------------------------------------ quality gates
fmt: ## Auto-format Python and Terraform
	$(BIN)/ruff format src tests scripts docs
	$(BIN)/ruff check --fix src tests scripts docs
	terraform fmt -recursive infra

lint: ## Lint Python + Terraform (no changes)
	$(BIN)/ruff format --check src tests scripts docs
	$(BIN)/ruff check src tests scripts docs
	terraform fmt -check -recursive infra
	$(TF) init -backend=false -input=false >/dev/null && $(TF) validate

typecheck: ## mypy --strict on src/
	$(BIN)/mypy

security: ## bandit (code), pip-audit (deps), checkov (IaC)
	$(BIN)/bandit -q -c pyproject.toml -r src
	$(BIN)/pip-audit --strict --progress-spinner off --disable-pip --require-hashes \
		-r requirements/base.txt -r requirements/dev.txt
	docker run --rm -v "$(CURDIR)/infra:/tf:ro" -v "$(CURDIR)/.checkov.yaml:/.checkov.yaml:ro" \
		$(CHECKOV_IMG) --quiet --compact --config-file /.checkov.yaml -d /tf

test: ## Unit tests with branch coverage (fails under 90%)
	$(BIN)/pytest -m "not integration" --cov --cov-report=term-missing --cov-report=xml

test-integration: ## End-to-end tests against Floci (needs: floci-up infra-up seed)
	$(BIN)/pytest -m integration -v

cov-html: ## Coverage report as HTML in htmlcov/
	$(BIN)/pytest -m "not integration" --cov --cov-report=html -q

docs: ## Build Sphinx HTML docs (warnings are errors)
	$(BIN)/sphinx-build -W --keep-going -q -b html docs docs/_build/html
	@echo "docs: file://$(CURDIR)/docs/_build/html/index.html"

check: lint typecheck security test docs ## Every gate: lint, types, security, tests, docs

# ------------------------------------------------------------------ local AWS + fleet
floci-up: ## Start the pinned Floci container and wait for health
	docker compose up -d
	@for i in $$(seq 1 30); do curl -fs -o /dev/null http://localhost:4566/_floci/health && exit 0; sleep 1; done; \
		echo "Floci did not become healthy" >&2; exit 1

floci-down: ## Stop Floci and remove everything it spawned (instances, registry, volumes)
	-docker ps -aq --filter "name=floci-aws-" | xargs docker rm -f >/dev/null 2>&1
	docker compose down
	@# Floci keeps ECR images and EC2 disks in named volumes and rebuilds ECR repos from them on
	@# start-up, so a clean slate must remove them too.
	-docker volume rm floci-aws-ecr-registry-data floci-aws-ec2-volumes >/dev/null 2>&1
	rm -f infra/terraform.tfstate infra/terraform.tfstate.backup

infra-up: ## terraform apply against Floci (bucket, ECR, DynamoDB, IAM, EC2 fleet)
	$(TF) init -input=false >/dev/null
	$(TF) apply -input=false -auto-approve

infra-down: ## terraform destroy
	$(TF) destroy -input=false -auto-approve

seed: ## Build/push v1 images + upload v1 configs, then deploy release 1.0.0 to every cluster
	$(BIN)/python scripts/seed.py --wave initial
	$(MAKE) bootstrap

bootstrap: ## Deploy the baseline releases so every device starts on known versions
	$(BIN)/fleetctl --cluster cluster-a release deploy releases/cluster-a/1.0.0.yaml --yes
	$(BIN)/fleetctl --cluster cluster-b release deploy releases/cluster-b/1.0.0.yaml --yes

seed-updates: ## Publish newer artifacts (1.1.0, 2.0.0 and a deliberately broken config)
	$(BIN)/python scripts/seed.py --wave updates

demo: ## Scripted end-to-end walkthrough
	./scripts/demo.sh

# ------------------------------------------------------------------ submission
package: clean ## Build submission.zip (no venv, state, secrets or caches)
	zip -qr submission.zip . \
		-x '.venv/*' '.git/*' 'infra/.terraform/*' 'infra/*.tfstate*' 'infra/.terraform.tfstate.lock.info' \
		   '.env' '*/__pycache__/*' '.pytest_cache/*' '.mypy_cache/*' '.ruff_cache/*' 'htmlcov/*' \
		   'docs/_build/*' '.coverage' 'coverage.xml' '*.egg-info/*' 'src/*.egg-info/*' '.fleetctl/*' \
		   '.DS_Store' '*/.DS_Store' '.vscode/*' '.idea/*' 'Infra Technical Challenge.pdf'
	@unzip -l submission.zip | tail -1

clean: ## Remove caches and build output
	rm -rf .pytest_cache .mypy_cache .ruff_cache htmlcov docs/_build .coverage coverage.xml submission.zip
	find . -name __pycache__ -not -path './.venv/*' -prune -exec rm -rf {} +
