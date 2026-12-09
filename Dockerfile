FROM python:3.10-alpine
ENV PYTHONBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app

WORKDIR /app

RUN apk add --no-cache gcc musl-dev libffi-dev openssl-dev

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip
RUN pip install --no-cache-dir -r requirements.txt uvicorn[standard]
# musiql-kg (submodule): the tag vocabulary SDK, pure Python + PyYAML.
COPY musiql-kg/pyproject.toml musiql-kg/README.md /tmp/musiql-kg/
COPY musiql-kg/musiql_kg /tmp/musiql-kg/musiql_kg
RUN pip install --no-cache-dir /tmp/musiql-kg && rm -rf /tmp/musiql-kg
COPY boto3_tools.py utility.py settings.py authtoken_api.py ./

COPY database ./database
COPY musiql ./musiql
COPY musiql_api ./musiql_api
COPY nl_search ./nl_search

RUN adduser -D appuser
USER appuser

EXPOSE 8000
CMD ["uvicorn", "musiql.server:app", "--host", "0.0.0.0", "--port", "8000"]