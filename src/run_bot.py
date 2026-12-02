from get_creds import get_creds
from kosokolovsky_telegram_bot import MyBot
from db_info.difference import DBAnalyzer
from connectors.mysql import SQLConnector
from main import doneOrNot
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import (ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, MessageHandler,
                          TypeHandler, filters)
from telegram_directory import BLOCKED_TEXT, directory
import task_viewer
import asyncio
import html
import re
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


# ─── /todo: homework tasks as buttons, statement, answer check (nothing is saved) ──────

MAX_BUTTONS = 90            # Telegram allows up to 100 buttons in one message
ATTEMPTS_PER_TASK = 20      # per bot restart — enough to retry, not enough to brute-force


def _task_label(task_num, num) -> str:
    return f"Task {task_num} · {num}"


async def todo(update: Update, context):
    """/todo — open homework tasks as buttons. Admin: /todo <student>."""
    chat_id = update.effective_chat.id
    is_admin = chat_id == directory.admin_id()
    if is_admin:
        if not context.args:
            await context.bot.send_message(chat_id=chat_id, text="Usage: /todo <student>")
            return
        name = context.args[0].strip().lower()
    else:
        name = directory.name_by_chat(chat_id)
        if not name:
            await context.bot.send_message(chat_id=chat_id,
                                           text="You are not connected. Open the link your teacher sent you.")
            return
    try:
        tasks = await asyncio.to_thread(task_viewer.open_tasks, name)
    except Exception as e:
        logging.exception(f"/todo failed for {name}: {e}")
        await context.bot.send_message(chat_id=chat_id, text="Something went wrong, please try again later.")
        return
    if not tasks:
        await context.bot.send_message(chat_id=chat_id, text="✅ All is done. Enjoy the moment!")
        return
    # which tasks this chat may open (callback data can be forged by a modified client)
    context.user_data["todo"] = set(tasks)
    buttons = [InlineKeyboardButton(f"{t} · {n}", callback_data=f"t:{t}:{n}") for t, n in tasks[:MAX_BUTTONS]]
    rows = [buttons[i:i + 4] for i in range(0, len(buttons), 4)]
    head = f"📌 ToDo{' for ' + name if is_admin else ''}: {len(tasks)} task(s). Tap a task to open it."
    if len(tasks) > MAX_BUTTONS:
        head += f"\nShowing the first {MAX_BUTTONS}."
    await context.bot.send_message(chat_id=chat_id, text=head, reply_markup=InlineKeyboardMarkup(rows))


async def _send_html(context, chat_id, text):
    """Telegram HTML; if the converted statement is not valid for Telegram — plain text."""
    try:
        await context.bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML",
                                       disable_web_page_preview=True)
    except BadRequest:
        plain = html.unescape(re.sub(r"</?(b|i|pre)>", "", text))
        await context.bot.send_message(chat_id=chat_id, text=plain, disable_web_page_preview=True)


async def open_task(update: Update, context):
    """Button 't:<task>:<num>' → statement, pictures, files; the next message is the answer."""
    query = update.callback_query
    await query.answer()
    chat_id = update.effective_chat.id
    task_num, num = (int(x) for x in query.data.split(":")[1:])
    if chat_id != directory.admin_id() and (task_num, num) not in context.user_data.get("todo", set()):
        await context.bot.send_message(chat_id=chat_id, text="This task is not in your homework. Use /todo.")
        return
    try:
        statement = await asyncio.to_thread(task_viewer.statement_html, task_num, num)
    except Exception as e:
        logging.exception(f"statement {task_num}/{num} failed: {e}")
        statement = None
    if not statement:
        await context.bot.send_message(chat_id=chat_id, text="Cannot load this task now. Please open it on the website.")
        return
    text, images, files = task_viewer.to_telegram(statement)
    await context.bot.send_message(chat_id=chat_id, text=f"📝 {_task_label(task_num, num)}")
    for part in task_viewer.split_text(text):
        await _send_html(context, chat_id, part)
    for i, url in enumerate(images, 1):
        data = await asyncio.to_thread(task_viewer.download, url)
        if not data or task_viewer.is_svg(data):
            await context.bot.send_message(chat_id=chat_id, text=f"[picture {i}] cannot be shown here — see the website.")
            continue
        try:
            await context.bot.send_photo(chat_id=chat_id, photo=data, caption=f"picture {i}")
        except BadRequest:
            await context.bot.send_document(chat_id=chat_id, document=data, filename=f"picture_{i}",
                                            caption=f"picture {i}")
    for url, name in files:
        data = await asyncio.to_thread(task_viewer.download, url)
        if not data:
            await context.bot.send_message(chat_id=chat_id, text=f"[file: {name}] cannot be downloaded — see the website.")
            continue
        # link text is usually the file name ("17.txt"); URLs are often /get_file?id=…
        base = url.split("?")[0].rsplit("/", 1)[-1]
        filename = name if "." in name else (base if "." in base else f"{name or 'file'}.dat")
        await context.bot.send_document(chat_id=chat_id, document=data, filename=filename)
    context.user_data["task"] = (task_num, num)
    await context.bot.send_message(
        chat_id=chat_id,
        text=(f"✍️ Send your answer for {_task_label(task_num, num)} as a message.\n"
              "It is only checked here and not saved — submit it on the website as well."))


async def check_answer(update: Update, context):
    """A text message after a task was opened → ✅ / ❌. The correct answer is never shown."""
    chat_id = update.effective_chat.id
    task = context.user_data.get("task")
    if not task:
        await context.bot.send_message(chat_id=chat_id, text="Use /todo to choose a task.")
        return
    attempts = context.user_data.setdefault("attempts", {})
    attempts[task] = attempts.get(task, 0) + 1
    if attempts[task] > ATTEMPTS_PER_TASK and chat_id != directory.admin_id():
        await context.bot.send_message(chat_id=chat_id,
                                       text="Too many attempts for this task. Please check it on the website.")
        return
    try:
        ok = await asyncio.to_thread(task_viewer.is_correct, task[0], task[1], update.message.text)
    except Exception as e:
        logging.exception(f"answer check {task} failed: {e}")
        ok = None
    label = _task_label(*task)
    if ok is None:
        text = f"Cannot check {label} now. Please check it on the website."
    elif ok:
        text = f"✅ Correct — {label}.\nDon't forget to submit it on the website."
    else:
        text = f"❌ Incorrect — {label}. Try again."
    await context.bot.send_message(chat_id=chat_id, text=text)


async def set_commands(application):
    await application.bot.set_my_commands([
        BotCommand("todo", "Homework tasks: open a task and check your answer"),
        BotCommand("check", "Homework tasks as a list"),
    ])


app.add_handler(CommandHandler("todo", todo))
app.add_handler(CallbackQueryHandler(open_task, pattern=r"^t:\d{1,2}:\d{1,7}$"))
app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, check_answer))
app.post_init = set_commands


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
