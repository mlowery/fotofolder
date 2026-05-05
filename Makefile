.PHONY: test docker-build docker-save docker-smoke

IMAGE ?= fotofolder:latest
IMAGE_TARBALL ?= fotofolder-image.tar

default: test

test:
	.venv/bin/python -m pytest

docker-build:
	docker build -t $(IMAGE) .

docker-save: docker-build
	docker save -o $(IMAGE_TARBALL) $(IMAGE)

docker-smoke: docker-build
	docker run --rm $(IMAGE) --version
