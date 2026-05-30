import os
import re
import requests
from bs4 import BeautifulSoup
from flask import Flask, request, abort
from linebot.v3 import WebhookHandler
from dotenv import load_dotenv
from apscheduler.schedulers.background import BackgroundScheduler

load_dotenv()  # 自動讀取同目錄下的 .env 檔
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    Configuration,
    ApiClient,
    MessagingApi,
    ReplyMessageRequest,
    TextMessage,
)
from linebot.v3.webhooks import MessageEvent, TextMessageContent

app = Flask(__name__)

# ── 從環境變數讀取 Line Bot 憑證 ──────────────────────────────────────
configuration = Configuration(access_token=os.environ["LINE_CHANNEL_ACCESS_TOKEN"])
handler = WebhookHandler(os.environ["LINE_CHANNEL_SECRET"])


# ── 爬取台灣股市資料（TWSE + 即時行情） ────────────────────────────────
def get_stock_info(stock_id: str) -> str:
    """
    從台灣證交所 API 取得股票即時行情與基本資訊。
    支援上市（TWSE）與上櫃（OTC）股票。
    """
    # 先嘗試上市（TWSE）
    twse_url = (
        f"https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
        f"?ex_ch=tse_{stock_id}.tw&json=1&delay=0"
    )
    otc_url = (
        f"https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
        f"?ex_ch=otc_{stock_id}.tw&json=1&delay=0"
    )

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Referer": "https://mis.twse.com.tw/stock/fibest.jsp",
    }

    data = None
    market = None

    for url, mkt in [(twse_url, "上市"), (otc_url, "上櫃")]:
        try:
            resp = requests.get(url, headers=headers, timeout=10)
            resp.raise_for_status()
            json_data = resp.json()
            msgArray = json_data.get("msgArray", [])
            if msgArray and msgArray[0].get("z", "-") != "-":
                data = msgArray[0]
                market = mkt
                break
        except Exception:
            continue

    if not data:
        return _get_stock_info_fallback(stock_id)

    # ── 解析欄位 ──────────────────────────────────────────────────────
    name       = data.get("n", "未知")
    price      = data.get("z", "-")       # 最新成交價
    open_p     = data.get("o", "-")       # 開盤價
    high       = data.get("h", "-")       # 最高價
    low        = data.get("l", "-")       # 最低價
    yesterday  = data.get("y", "-")       # 昨收價
    volume     = data.get("v", "-")       # 成交量（張）
    time_str   = data.get("t", "-")       # 最後更新時間

    # 計算漲跌
    try:
        chg = float(price) - float(yesterday)
        chg_pct = chg / float(yesterday) * 100
        arrow = "🔺" if chg >= 0 else "🔻"
        chg_str = f"{arrow} {chg:+.2f}（{chg_pct:+.2f}%）"
    except Exception:
        chg_str = "-"

    msg = (
        f"📊 {name}（{stock_id}）{market}\n"
        f"{'─' * 22}\n"
        f"💰 最新成交：{price} 元\n"
        f"📈 漲跌幅：{chg_str}\n"
        f"🏁 開盤：{open_p}　昨收：{yesterday}\n"
        f"🔝 最高：{high}　🔽 最低：{low}\n"
        f"📦 成交量：{volume} 張\n"
        f"🕐 更新時間：{time_str}"
    )
    return msg


def _get_stock_info_fallback(stock_id: str) -> str:
    """
    備用方案：從 Yahoo Finance（台灣）爬取基本資訊。
    """
    url = f"https://tw.stock.yahoo.com/quote/{stock_id}.TW"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        )
    }
    try:
        resp = requests.get(url, headers=headers, timeout=10)
        soup = BeautifulSoup(resp.text, "html.parser")

        # 股票名稱
        name_tag = soup.find("h1")
        name = name_tag.get_text(strip=True) if name_tag else stock_id

        # 當前股價
        price_tag = soup.find("span", class_=re.compile(r"Fz\(32px\)"))
        price = price_tag.get_text(strip=True) if price_tag else "無法取得"

        return (
            f"📊 {name}（{stock_id}）\n"
            f"{'─' * 22}\n"
            f"💰 目前股價：{price} 元\n"
            f"⚠️ 即時資料暫時無法取得，顯示延遲報價"
        )
    except Exception as e:
        return f"❌ 查詢失敗，請確認股票代號是否正確。\n（代號：{stock_id}）"


def parse_query(text: str):
    """
    解析使用者訊息，支援格式：
      - 純數字：2330
      - 查 2330
      - 股票 2330
      - 2330 台積電（取前面數字）
    """
    text = text.strip()
    match = re.search(r"\b(\d{4,6})\b", text)
    if match:
        return match.group(1)
    return None


def build_help_message() -> str:
    return (
        "📌 使用說明\n"
        "─────────────────────\n"
        "直接輸入股票代號即可查詢：\n\n"
        "  2330　　→ 台積電\n"
        "  2412　　→ 中華電\n"
        "  00878　 → 國泰永續高股息\n\n"
        "也支援格式：\n"
        "  查 2330\n"
        "  股票 2412\n"
        "─────────────────────\n"
        "輸入「說明」可重新顯示此訊息"
    )


# ── Line Webhook 端點 ─────────────────────────────────────────────────
@app.route("/callback", methods=["POST"])
def callback():
    signature = request.headers.get("X-Line-Signature", "")
    body = request.get_data(as_text=True)
    try:
        handler.handle(body, signature)
    except InvalidSignatureError:
        abort(400)
    return "OK"


@handler.add(MessageEvent, message=TextMessageContent)
def handle_message(event):
    user_text = event.message.text.strip()

    if user_text in ("說明", "help", "Help", "?", "？"):
        reply_text = build_help_message()
    else:
        stock_id = parse_query(user_text)
        if stock_id:
            reply_text = get_stock_info(stock_id)
        else:
            reply_text = (
                "❓ 請輸入有效的股票代號（4~6位數字）\n"
                "例如：2330、00878\n\n"
                "輸入「說明」查看完整使用方式"
            )

    with ApiClient(configuration) as api_client:
        line_bot_api = MessagingApi(api_client)
        line_bot_api.reply_message(
            ReplyMessageRequest(
                reply_token=event.reply_token,
                messages=[TextMessage(text=reply_text)],
            )
        )

# ── Health check 端點（讓 Render 確認服務存活） ───────────────────────
@app.route("/health", methods=["GET"])
def health():
    return "OK", 200

# ── Keep-alive：每 10 分鐘 ping 自己，防止 Render 免費版休眠 ──────────
def keep_alive():
    url = os.environ.get("RENDER_EXTERNAL_URL")
    if url:
        try:
            requests.get(f"{url}/health", timeout=10)
            print("[Keep-alive] ping 成功")
        except Exception as e:
            print(f"[Keep-alive] ping 失敗：{e}")
 
 
scheduler = BackgroundScheduler()
scheduler.add_job(keep_alive, "interval", minutes=10)
scheduler.start()
 
 
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)