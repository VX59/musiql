FROM python:3.10-alpine
ENV PYTHONBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app

WORKDIR /app

RUN apk add --no-cache gcc musl-dev libffi-dev openssl-dev

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip
RUN pip install --no-cache-dir -r requirements.txt uvicorn[standard]
COPY boto3_tools.py utility.py settings.py authtoken_api.py ./

COPY database ./database
COPY musiql ./musiql
COPY musiql_api ./musiql_api
COPY nl_search ./nl_search
# nl_search/tag_args.py imports tagging.labels (plain Python); not the torch tagger.
COPY tagging/__init__.py tagging/labels.py ./tagging/

RUN adduser -D appuser
USER appuser

EXPOSE 8000
CMD ["uvicorn", "musiql.server:app", "--host", "0.0.0.0", "--port", "8000"]