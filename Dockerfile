FROM python:3.12-slim
WORKDIR /app
# 同梱の pip は古い certifi（侵害された eMudhra の emSign ECC Root CA - G3 を含む）を使うので、
# 先にハッシュを固定して pip 26.2.2 以上へ上げる
RUN pip install --no-cache-dir "pip @ https://files.pythonhosted.org/packages/3f/06/3e4420302363fbb71be3c7f35ce042f54bfca330e3e66b3a2e3c4cca579f/pip-26.2.2-py3-none-any.whl#sha256=fd7f4dfa8190e014013b9f08f3e973f4e4c26ffd179a204895533a7254813a70"
# 依存は uv.lock から書き出した requirements.txt で、間接の依存も含めて版とハッシュを固定して入れる
# （uv export --no-dev --no-emit-project --frozen -o requirements.txt）
COPY requirements.txt ./
RUN pip install --no-cache-dir --require-hashes -r requirements.txt
COPY app.py game.py ./
COPY static ./static
ENV DB_PATH=/data/scoreboard.db
VOLUME /data
EXPOSE 8000
# 状態の書き込みを1プロセスに集約するため worker は1つ
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
