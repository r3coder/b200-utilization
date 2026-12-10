"""B200 실황 모니터 — 단독 실행용 Flask 앱.

GPU 패널(/gpu/)과 Slack 슬래시 커맨드(/slack/userset, /slack/gpualert)를 띄운다.
설정은 .env (예시는 .env.example).
"""
import hashlib
import hmac
import logging
import os
import time

from dotenv import load_dotenv
from flask import Flask, abort, jsonify, redirect, request

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

import gpu_panel  # noqa: E402  (load_dotenv 이후에 환경변수를 읽어야 함)

app = Flask(__name__)
SLACK_SIGNING_SECRET = os.getenv("SLACK_SIGNING_SECRET", "")


def verify_slack_signature(req) -> bool:
    """요청이 실제로 Slack 에서 왔는지 확인. Signing Secret 이 없으면 슬래시 커맨드를 받지 않는다."""
    if not SLACK_SIGNING_SECRET:
        return False
    signature = req.headers.get("X-Slack-Signature", "")
    timestamp = req.headers.get("X-Slack-Request-Timestamp", "")
    try:
        if abs(time.time() - int(timestamp)) > 300:  # 재전송 공격 방지
            return False
    except ValueError:
        return False
    base = f"v0:{timestamp}:{req.get_data(as_text=True)}"
    computed = "v0=" + hmac.new(SLACK_SIGNING_SECRET.encode(), base.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(computed, signature)


@app.route("/slack/userset", methods=["POST"])
def slack_userset():
    """/userset <닉네임> — 본인 Slack 계정과 클러스터 닉네임 연결 (DM 알림용)."""
    if not verify_slack_signature(request):
        abort(403)
    reply = gpu_panel.userset(request.form.get("user_id", ""), request.form.get("text", ""))
    return jsonify({"response_type": "ephemeral", "text": reply})


@app.route("/slack/gpualert", methods=["POST"])
def slack_gpualert():
    """/gpualert [on|off|status] — GPU 가 비어 있으면 DM 알림 (토글)."""
    if not verify_slack_signature(request):
        abort(403)
    reply = gpu_panel.gpualert(request.form.get("user_id", ""), request.form.get("user_name", ""),
                               request.form.get("text", ""))
    return jsonify({"response_type": "ephemeral", "text": reply})


@app.route("/")
def root():
    return redirect("/gpu/")


@app.route("/health")
def health():
    return jsonify({"status": "ok"})


gpu_panel.init_app(app)


if __name__ == "__main__":
    app.run(host=os.getenv("HOST", "0.0.0.0"), port=int(os.getenv("PORT", "5000")))
