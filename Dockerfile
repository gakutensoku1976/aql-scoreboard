# 土台は digest で固定する（更新するとき: docker buildx imagetools inspect python:3.12-slim）
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
WORKDIR /app
# 同梱の pip は古い certifi（侵害された eMudhra の emSign ECC Root CA - G3 を含む）を使うので、
# 先にハッシュを固定して pip 26.2.2 以上へ上げる
RUN pip install --no-cache-dir "pip @ https://files.pythonhosted.org/packages/81/58/267b69da183283de67d6f1567dca30b7725f556a5a96451a096e426097e4/pip-26.3.1-py3-none-any.whl#sha256=5a08f47025d7d2502ca1434017098ba9ad26ab253cbfde8065aa4accc0d22afb"
# 依存は uv.lock から書き出した requirements.txt で、間接の依存も含めて版とハッシュを固定して入れる
# （uv export --no-dev --no-emit-project --frozen -o requirements.txt）
COPY requirements.txt ./
RUN pip install --no-cache-dir --require-hashes -r requirements.txt
COPY app.py game.py ./
COPY static ./static
# 一般ユーザーで動かす。/data はこのユーザーの所有にする（root で動かしていた版のボリュームは、
# 起動の前に中身の所有者を 10001:10001 に変える。README の「デプロイ」）
RUN useradd --system --uid 10001 --user-group --no-create-home --shell /usr/sbin/nologin app \
    && mkdir /data && chown 10001:10001 /data
ENV DB_PATH=/data/scoreboard.db PYTHONDONTWRITEBYTECODE=1
VOLUME /data
USER 10001:10001
EXPOSE 8000
# 状態の書き込みを1プロセスに集約するため worker は1つ
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
