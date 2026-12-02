from get_creds import get_creds
from kosokolovsky_telegram_bot import MyBot
from db_info.difference import DBAnalyzer
from connectors.mysql import SQLConnector
from main import doneOrNot
from telegram import Update
from telegram.ext import ApplicationHandlerStop, CommandHandler, TypeHandler
from telegram_directory import BLOCKED_TEXT, directory
import asyncio
import threading
import configparser


# import nest_asyncio
# nest_asyncio.apply()

import logging
import os


log_dir = os.path.join(os.getcwd(), "logs")
os.makedirs(log_dir, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format='[%(asctime)s] %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(os.path.join(log_dir, "bot_stdout.log")),
        logging.StreamHandler()
    ]
)


USERS, TOKEN, API_URL = get_creds()

config = configparser.ConfigParser()
config.read("creds.ini")


dbname = config["MAIN"]["dbname"]
username = config["MAIN"]["username"]
password = config["MAIN"]["password"]
rds_endpoint = config["MAIN"]["rds_endpoint"]

# Пароль в лог не пишем (раньше здесь логировались все доступы к RDS)
logging.info(f"DB: {dbname} at {rds_endpoint}")

# Кто есть кто — таблицы сайта (Administration), creds.ini как запасной вариант
MyBot.directory = directory


app = MyBot.run_bot(TOKEN)


async def access_gate(update: Update, context):
    """Перед любым обработчиком: заблокированному админом ученику — одно сообщение,
    дальше обработка не идёт."""
    chat = update.effective_chat
    if chat is None:
        return
    try:
        blocked = directory.is_blocked_chat(chat.id)
    except Exception as e:
        logging.warning(f"access check failed for chat {chat.id}: {e}")
        return
    if blocked:
        logging.info(f"Blocked chat {chat.id} tried: {update.effective_message.text if update.effective_message else ''}")
        await context.bot.send_message(chat_id=chat.id, text=BLOCKED_TEXT)
        raise ApplicationHandlerStop


async def start(update: Update, context):
    """/start <код> — подключение по одноразовой ссылке t.me/<бот>?start=<код> с сайта."""
    chat_id = update.effective_chat.id
    if not context.args:
        name = directory.name_by_chat(chat_id)
        text = (f"✅ You are connected as {name}." if name
                else "Hi! To connect, open the link your teacher sent you.")
        await context.bot.send_message(chat_id=chat_id, text=text)
        return
    try:
        username = directory.link(context.args[0].strip(), chat_id)
    except Exception as e:
        logging.exception(f"link failed for chat {chat_id}: {e}")
        await context.bot.send_message(chat_id=chat_id, text="Something went wrong, please try again later.")
        return
    if username is None:
        await context.bot.send_message(
            chat_id=chat_id, text="This link is invalid or has expired. Please ask your teacher for a new one.")
        return
    logging.info(f"Chat {chat_id} linked to {username}")
    await context.bot.send_message(
        chat_id=chat_id, text=f"✅ Connected as {username}. Use /check to see your homework tasks.")
    try:
        await context.bot.send_message(chat_id=directory.admin_id(), text=f"Telegram connected: {username}")
    except Exception as e:
        logging.warning(f"cannot notify admin about link: {e}")


app.add_handler(TypeHandler(Update, access_gate), group=-1)
app.add_handler(CommandHandler("start", start))


def format_missing_tasks_markdown(missing_tasks):
    if not missing_tasks:
        return "✅ All is done. Enjoy the moment!"

    message = "*📌 ToDo:*\n\n"
    for task, nums in missing_tasks.items():
        nums_str = ", ".join(map(str, nums))
        message += f"• *Task {task}:* \n\t`{nums_str}`\n\n"

    return message


def get_student_name_from_chat(chat_id):
    return directory.name_by_chat(chat_id)


obj = DBAnalyzer()


async def periodic_update_loop(app, interval):
    while True:
        logging.info("Running periodic DB update...")
        try:
            # Список учеников перечитывается каждый круг: новые подключения с сайта
            # подхватываются без перезапуска бота; заблокированные пропускаются
            directory.refresh(force=True)
            USERS = {n: c for n, c in directory.all_chats().items() if not directory.is_blocked_name(n)}
            for student_name in USERS.keys():
                logging.info(student_name)
                nums = doneOrNot(student_name=student_name)
                logging.info(f"Missing tasks: {nums}")
                formatted_message = format_missing_tasks_markdown(nums)
                chat_id = USERS[student_name]
                logging.info(f"Updating bot_data[{chat_id}] = {formatted_message}")
                app.bot_data[f"custom_message_{chat_id}"] = formatted_message
        except Exception as e:
            logging.exception(f'ERROR during periodic update: {e}')
        await asyncio.sleep(interval)



def start_bot():
    asyncio.run(periodic_update_loop(app, interval=60))

if __name__ == '__main__':
    threading.Thread(target=start_bot, daemon=True).start()

    app.run_polling()
