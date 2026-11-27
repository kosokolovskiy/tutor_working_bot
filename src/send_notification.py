import configparser
from get_creds import get_creds
from kosokolovsky_telegram_bot import MyBot
import argparse
import requests
from db_info.difference import DBAnalyzer
import os

from connectors.mysql import SQLConnector
from telegram_directory import directory



creds_path = os.path.join(os.path.dirname(__file__), "../creds.ini")

config = configparser.ConfigParser()
config.read(creds_path)


dbname = config["MAIN"]["dbname"]
username = config["MAIN"]["username"]
password = config["MAIN"]["password"]
rds_endpoint = config["MAIN"]["rds_endpoint"]


parser = argparse.ArgumentParser('TelegramBot Parser')
parser.add_argument('--username', type=str, required=True)
parser.add_argument('--homework', type=int, required=True)
args = parser.parse_args()

def format_missing_tasks_markdown(missing_tasks):
    if not missing_tasks:
        return "✅ All is done. Enjoy the moment!"

    message = "*📌 ToDo:*\n\n"
    for task, nums in missing_tasks.items():
        nums_str = ", ".join(map(str, nums))
        message += f"• *Task {task}:* \n\t`{nums_str}`\n\n"

    return message


USERS, TOKEN, API_URL = get_creds()
# Кто есть кто — таблицы сайта (Administration), creds.ini как запасной вариант
MyBot.directory = directory

student_name = args.username.strip().lower()
homework = args.homework


def post(chat_id, data):
    """Отправка с проверкой ответа: 403 — ученик заблокировал бота (видно в Administration)."""
    r = requests.post(API_URL, data={'chat_id': chat_id, **data}, timeout=15)
    if r.status_code == 403:
        directory.mark_bot_blocked_by_user(chat_id)
    elif not r.ok:
        print(f"Telegram error {r.status_code} for chat {chat_id}: {r.text[:200]}")
    return r


chat_id = directory.chat_by_name(student_name)
if directory.is_blocked_name(student_name):
    print(f"{student_name}: bot access is blocked by the admin — nothing sent")
    chat_id = None
elif chat_id is None:
    print(f"{student_name}: no Telegram chat (not connected on the site and not in creds.ini)")

if homework:
    if chat_id is not None:
        post(chat_id, {'text': f'Homework is added successfully for {student_name}'})
    post(directory.admin_id(), {'text': f'Homework is added successfully for admin'})
elif chat_id is not None:
    print('Start of Analysis...')
    obj = DBAnalyzer()
    filtered_df = obj._get_mongo_df(student_name)


    with SQLConnector(dbname, username, password, rds_endpoint) as sql_conn:
        nums = obj._compare_assigned_done(sql_conn, student_name, filtered_df)

    formatted_message = format_missing_tasks_markdown(nums)

    post(chat_id, {'text': formatted_message, 'parse_mode': 'MarkdownV2'})