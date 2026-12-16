PY ?= .venv/bin/python
TAG ?= dev
ACR ?= $(shell terraform -chdir=../infra/terraform output -raw acr_name 2>/dev/null)

test:
	$(PY) -m pytest tests -q
run-diag-mock:
	@echo 'Demo UI: http://127.0.0.1:8200/demo'
	DEMO_UI=1 LLM_MODE=mock SEARCH_PROVIDER=fixture SEARCH_FIXTURE_FILE=tests/fixtures_search.json scripts/run_local_diag.sh
run-diag:
	scripts/run_local_diag.sh
run-local-mock:
	LLM_MODE=mock scripts/run_local.sh
run-local:
	scripts/run_local.sh
eval:
	$(PY) eval/run_eval.py --url http://127.0.0.1:8100
manifests:
	$(PY) deploy/gen_manifests.py
validate-manifests:
	kubectl kustomize deploy/k8s > /dev/null && echo "kustomize ok"
secrets:
	deploy/create_secrets.sh
# the next three change real resources (ACR build, kubectl apply); they only run when invoked
image:
	az acr build -r $(ACR) -t canlab-agents:$(TAG) .
deploy:
	rm -rf deploy/.build && cp -r deploy/k8s deploy/.build
	cd deploy/.build && kustomize edit set image canlab-agents=$(ACR).azurecr.io/canlab-agents:$(TAG) && kubectl apply -k .
	rm -rf deploy/.build
gen-dbc-frames:
	$(PY) -m candiag.vehicle.framegen --scenario all

.PHONY: gen-dbc-frames manifests validate-manifests secrets image deploy run-diag-mock run-diag test run-local-mock run-local eval
