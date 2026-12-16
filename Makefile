PYTHON ?= python3
PORT ?= 8766

.PHONY: test test-cloud test-client bundle bundle-debug serve bench

test: test-cloud test-client

test-cloud:
	PYTHONPATH=cloud $(PYTHON) -m pytest cloud/tests -v

test-client:
	client/scripts/test.sh

bundle:
	FREEFALL_LOCAL_SIGN=1 client/scripts/bundle.sh

bundle-debug:
	FREEFALL_CONFIG=debug FREEFALL_LOCAL_SIGN=1 client/scripts/bundle.sh

serve:
	$(PYTHON) cloud/scripts/run_local_cloud.py $(PORT)

bench:
	PYTHONPATH=cloud $(PYTHON) -m skydive_cloud bench --url http://127.0.0.1:$(PORT)
