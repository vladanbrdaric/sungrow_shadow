FROM python:3.12-alpine
RUN pip install --no-cache-dir "pymodbus>=3.6" requests
WORKDIR /app
COPY sungrow_shadow.py index.html ./
CMD ["python3", "-u", "sungrow_shadow.py"]
