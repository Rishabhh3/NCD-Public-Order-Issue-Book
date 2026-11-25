BASE_URL ?= http://localhost:8000
ADMIN_KEY ?= dev-admin-key
export ADMIN_KEY

.PHONY: up down logs burst burst-small

up:            ## build and start API + Postgres
	docker compose up --build -d
	@echo "waiting for readiness..."; until curl -sf $(BASE_URL)/readyz >/dev/null; do sleep 1; done; echo "ready on $(BASE_URL)"

down:          ## stop and delete the local database
	docker compose down -v

logs:
	docker compose logs -f api

burst:         ## full stampede: make burst BASE_URL=https://... ADMIN_KEY=...
	./burst.sh $(BASE_URL)

burst-small:   ## quick sanity run
	./burst.sh $(BASE_URL) --clients 2000 --quota 3000 --s1-cap 600 --concurrency 200
