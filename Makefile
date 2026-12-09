.PHONY: install test simulate markets paper docker-test docker-paper

install:
	python -m pip install -e ".[dev]"

test:
	python -m pytest -q

simulate:
	pmbot simulate --seed 42

markets:
	pmbot markets --limit 10

paper:
	pmbot --config config/config.example.yaml paper --minutes 30

docker-test:
	docker compose run --rm test

docker-paper:
	docker compose up paper
