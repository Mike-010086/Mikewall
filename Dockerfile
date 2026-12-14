# Mikewall demo image: runs the offline quickstart end to end.
#   docker build -t mikewall . && docker run --rm mikewall
FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
COPY examples ./examples

RUN pip install --no-cache-dir .

# No API key needed: the example drives the framework with a mock LLM.
CMD ["python", "examples/quickstart.py"]
