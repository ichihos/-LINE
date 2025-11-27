import os
import requests
import time
from flask import Flask, request, abort
from linebot import LineBotApi, WebhookHandler
from linebot.exceptions import InvalidSignatureError
from linebot.models import MessageEvent, TextMessage, ImageMessage, TextSendMessage
from io import BytesIO
from PIL import Image
import vertexai
from vertexai.preview.generative_models import GenerativeModel, Part

app = Flask(__name__)

# 環境変数から取得
LINE_CHANNEL_ACCESS_TOKEN = os.environ.get('LINE_CHANNEL_ACCESS_TOKEN')
LINE_CHANNEL_SECRET = os.environ.get('LINE_CHANNEL_SECRET')
GCP_PROJECT_ID = os.environ.get('GCP_PROJECT_ID')
GCP_LOCATION = os.environ.get('GCP_LOCATION', 'us-central1')

line_bot_api = LineBotApi(LINE_CHANNEL_ACCESS_TOKEN)
handler = WebhookHandler(LINE_CHANNEL_SECRET)

# Vertex AIの初期化
vertexai.init(project=GCP_PROJECT_ID, location=GCP_LOCATION)
model = GenerativeModel('gemini-2.5-flash')

# ユーザーごとの履歴を保存(本番環境ではRedisやDBを使用)
user_history = {}
LOADING_IMAGE = "__IMAGE_LOADING__"

@app.route("/callback", methods=['POST'])
def callback():
    signature = request.headers['X-Line-Signature']
    body = request.get_data(as_text=True)
    
    try:
        handler.handle(body, signature)
    except InvalidSignatureError:
        abort(400)
    except Exception as e:
        import traceback
        error_log = f"Webhook Error: {str(e)}\n{traceback.format_exc()}"
        print(error_log)  # Cloud Runのログに出力
        # エラーでも200を返す(LINEからのリトライを防ぐ)
        return 'Error logged', 200
    
    return 'OK'

@handler.add(MessageEvent, message=TextMessage)
def handle_text_message(event):
    try:
        # ソースの種類を判定(user, group, room)
        source_type = event.source.type
        
        # ユーザーIDまたはグループIDを取得
        if source_type == 'user':
            conversation_id = event.source.user_id
        elif source_type == 'group':
            conversation_id = event.source.group_id
        elif source_type == 'room':
            conversation_id = event.source.room_id
        else:
            return
        
        text = event.message.text.strip()
        
        # 特定のメンション判定(@山内カロリー)
        target_mention = '@山内カロリー'
        if target_mention not in text:
            # @山内カロリー が含まれていない場合は無視
            # 通常のテキストは履歴として保存(画像の説明などの可能性があるため)
            # ただし、画像ロード中の場合は上書きしないように注意が必要だが、
            # ここではシンプルにテキストが来たらテキストで上書きする仕様とする。
            # (画像送信 -> 即座にテキスト送信の場合、画像がロード中なら待つべきか？
            #  いや、メンションなしテキストなら関係ない)
            user_history[conversation_id] = text
            return

        # ここまで来たらカロリー計算対象
        
        # 画像ロード中の場合は待機
        retry_count = 0
        max_retries = 10  # 0.5s * 10 = 5秒待機
        while conversation_id in user_history and user_history[conversation_id] == LOADING_IMAGE:
            if retry_count >= max_retries:
                break
            time.sleep(0.5)
            retry_count += 1
        
        # 履歴から最近の食べ物情報を取得
        if conversation_id in user_history and user_history[conversation_id]:
            food_info = user_history[conversation_id]
            
            # 画像データの場合
            if isinstance(food_info, BytesIO):
                calorie_result = estimate_calories_from_image(food_info)
            # テキストデータの場合
            else:
                # 履歴がテキストの場合、それは無視して今のテキストを使うべきか？
                # 仕様: 画像+@山内カロリー -> 画像判定
                # 仕様: @山内カロリー+食べ物 -> テキスト判定
                # 履歴にあるのがテキストなら、それは前の会話の残りかもしれないので、
                # 今回のメッセージに食べ物名が含まれているならそっちを優先したい。
                
                # 今回のテキストからメンションを除去
                food_text = text.replace(target_mention, '').strip()
                
                if food_text:
                    calorie_result = estimate_calories_from_text(food_text)
                else:
                    # 今回のテキストがメンションのみなら、履歴(直前のテキスト)を使う
                    calorie_result = estimate_calories_from_text(food_info)
            
            reply_text = calorie_result
            # 履歴をクリア
            user_history[conversation_id] = None
        else:
            # 直接テキストで食べ物が記載されている場合
            # メンションを除去
            food_text = text.replace(target_mention, '').strip()
            
            if food_text:
                calorie_result = estimate_calories_from_text(food_text)
                reply_text = calorie_result
            else:
                reply_text = "先に画像または食べ物の名前を送信してから、「@山内カロリー」と送信してください。\n\n例:\n1. 「ラーメン」と送信\n2. 「@山内カロリー」と送信\nまたは「ラーメン @山内カロリー」と送信"
        
        line_bot_api.reply_message(
            event.reply_token,
            TextSendMessage(text=reply_text)
        )
    except Exception as e:
        import traceback
        error_message = f"❌ エラーが発生しました:\n\n{str(e)}\n\n--- トレースバック ---\n{traceback.format_exc()}"
        line_bot_api.reply_message(
            event.reply_token,
            TextSendMessage(text=error_message[:2000])  # LINEの文字数制限対応
        )

@handler.add(MessageEvent, message=ImageMessage)
def handle_image_message(event):
    try:
        # ソースの種類を判定(user, group, room)
        source_type = event.source.type
        
        # 会話IDを取得
        if source_type == 'user':
            conversation_id = event.source.user_id
        elif source_type == 'group':
            conversation_id = event.source.group_id
        elif source_type == 'room':
            conversation_id = event.source.room_id
        else:
            return
        
        # ロード中フラグを立てる
        user_history[conversation_id] = LOADING_IMAGE
        
        message_id = event.message.id
        
        # LINE APIから画像を取得
        message_content = line_bot_api.get_message_content(message_id)
        image_data = BytesIO(message_content.content)
        
        # 画像を履歴として保存
        user_history[conversation_id] = image_data
        
        # グループでは自動返信しない(1対1の場合のみ返信)
        if source_type == 'user':
            reply_text = "画像を受け取りました!\n「@山内カロリー」と送信するとカロリーを推定します。"
            line_bot_api.reply_message(
                event.reply_token,
                TextSendMessage(text=reply_text)
            )
        # グループでは何も返信しない(既読のみつく)
        
    except Exception as e:
        import traceback
        error_message = f"❌ 画像処理エラー:\n\n{str(e)}\n\n--- トレースバック ---\n{traceback.format_exc()}"
        line_bot_api.reply_message(
            event.reply_token,
            TextSendMessage(text=error_message[:2000])
        )

def estimate_calories_from_text(food_description):
    """テキストからカロリーを推定"""
    prompt = f"""
以下の食べ物のカロリーを推定してください。

食べ物: {food_description}

以下の形式で回答してください:
- 食事名
- 推定カロリー: XXX kcal
- 主な栄養素(タンパク質、脂質、炭水化物)
- 一言コメント（ダイエット中の山内くんへのメッセージ）

【重要】
・端的な回答を心がけてください。
"""
    
    try:
        response = model.generate_content(prompt)
        base_message = response.text
        
        return base_message
    except Exception as e:
        import traceback
        return f"❌ カロリー推定エラー:\n\n{str(e)}\n\nプロジェクトID: {os.environ.get('GCP_PROJECT_ID')}\nリージョン: {os.environ.get('GCP_LOCATION')}\n\n{traceback.format_exc()}"

def estimate_calories_from_image(image_data):
    """画像からカロリーを推定"""
    try:
        # PILで画像を開く
        image = Image.open(image_data)
        
        # 画像をバイト列に変換
        img_byte_arr = BytesIO()
        image.save(img_byte_arr, format='PNG')
        img_byte_arr.seek(0)
        
        prompt = """
この画像に写っている食事全体のカロリーを推定してください。

以下の形式で回答してください:
- 食事名
- 推定カロリー: XXX kcal（推定根拠　例：白ごはんXXkcal 味噌汁XXkcal）
- 主な栄養素(タンパク質、脂質、炭水化物)
- 一言コメント（ダイエット中の山内くんへのメッセージ）

【重要】
・端的な回答を心がけてください。
"""
        
        # Vertex AI用のPartオブジェクトを作成
        image_part = Part.from_data(
            data=img_byte_arr.read(),
            mime_type="image/png"
        )
        
        response = model.generate_content([prompt, image_part])
        base_message = response.text
        
        return base_message
    except Exception as e:
        import traceback
        return f"❌ 画像からのカロリー推定エラー:\n\n{str(e)}\n\nプロジェクトID: {os.environ.get('GCP_PROJECT_ID')}\nリージョン: {os.environ.get('GCP_LOCATION')}\n\n--- トレースバック ---\n{traceback.format_exc()[:1000]}"



if __name__ == "__main__":
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port)