# Build the image that runs on the Raspberry Pi (see scripts/home-image.sh).
# Deploying it is done from the raspberry repository: ./pi release peugeot

export REGISTRY ?=

.PHONY: test image test-image image-name push

test:
	@scripts/home-image.sh test

# The tests run first; SKIP_TESTS=1 builds without them.
image:
	@[ "$(SKIP_TESTS)" = "1" ] || scripts/home-image.sh test
	@scripts/home-image.sh image

test-image:
	@scripts/home-image.sh test-image

image-name:
	@scripts/home-image.sh name

push:
	@scripts/home-image.sh push
