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
eval:
	$(PY) eval/run_diag_eval.py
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
	@test -n "$(ACR)" || { echo "error: ACR is empty; run: make deploy ACR=<acr name> TAG=<tag>"; exit 1; }
	rm -rf deploy/.build && cp -r deploy/k8s deploy/.build
	sed -i 's#REPLACE_ME.azurecr.io/canlab-agents#$(ACR).azurecr.io/canlab-agents#; s#newTag: .*#newTag: $(TAG)#' deploy/.build/kustomization.yaml
	kubectl apply -k deploy/.build
	rm -rf deploy/.build
eval-signals:
	PYTHONPATH=. $(PY) scripts/eval_signals.py

gen-dbc-frames:
	$(PY) -m candiag.vehicle.framegen --scenario all

.PHONY: eval-signals gen-dbc-frames manifests validate-manifests secrets image deploy run-diag-mock run-diag test eval
