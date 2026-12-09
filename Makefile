.PHONY: install test simulate markets paper replay docker-test docker-paper

install:
	python -m pip install -e ".[dev]"

test:
	python -m pytest -q

simulate:
	pmbot simulate --seed 42

markets:
	pmbot markets --limit 10

paper:
	pmbot --config config/demo.yaml paper

replay:
	pmbot replay --scenario all --loop

docker-test:
	docker compose run --rm test

docker-paper:
	docker compose up paper
