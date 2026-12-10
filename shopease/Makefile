# ShopEase local commands. Run from the shopease/ directory.
COMPOSE ?= docker compose
URL ?= http://localhost:8080
DURATION ?= 60s

.PHONY: up down logs ps smoke loadgen-steady loadgen-peak

up:            ## build and start the 5 services, wait until healthy
	$(COMPOSE) up -d --build --wait

down:          ## stop and remove everything (in-memory carts and orders are lost)
	$(COMPOSE) --profile loadgen down --remove-orphans

logs:          ## follow JSON logs of all services
	$(COMPOSE) logs -f --tail=50

ps:
	$(COMPOSE) ps

smoke:         ## place one real order through the frontend
	python3 scripts/smoke_order.py $(URL)

loadgen-steady:  ## simulated customers, low RPS, for DURATION (start the shop first: make up)
	mkdir -p loadgen/results
	LOADGEN_MODE=steady LOADGEN_DURATION=$(DURATION) $(COMPOSE) --profile loadgen run --rm --build --no-deps \
		--user "$$(id -u):$$(id -g)" loadgen
	@cat loadgen/results/summary.json

loadgen-peak:    ## many fast customers, for DURATION
	mkdir -p loadgen/results
	LOADGEN_MODE=peak LOADGEN_DURATION=$(DURATION) $(COMPOSE) --profile loadgen run --rm --build --no-deps \
		--user "$$(id -u):$$(id -g)" loadgen
	@cat loadgen/results/summary.json
