# The positions worker. Needs SWINT_POSITIONS_DSN, for the role swint_positions (migration 015). Opens no port.
# The model is in the image and checked by hash, so nothing is downloaded while it runs.
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 SWINT_MODEL_DIR=/model OPENBLAS_NUM_THREADS=1
RUN mkdir /model                                          # first: ADD would give the folder --chmod as well, and then nobody but root could open it
ARG MODEL=https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/resolve/1110a243fdf4706b3f48f1d95db1a4f5529b4d41
ADD --checksum=sha256:b941bf19f1f1283680f449fa6a7336bb5600bdcd5f84d10ddc5cd72218a0fd21 --chmod=644 $MODEL/onnx/model_quint8_avx2.onnx /model/model.onnx
ADD --checksum=sha256:be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037 --chmod=644 $MODEL/tokenizer.json /model/tokenizer.json
RUN useradd --create-home --uid 10001 swint
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir --no-deps -r requirements.txt
COPY space.py model.py worker.py ./
USER swint
CMD ["python", "worker.py"]
