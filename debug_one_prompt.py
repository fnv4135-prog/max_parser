import sqlite3
from utils.ai_filter import PROMPT_TEMPLATE_CITY, FOLDER_REGIONS, _classify_sync

PID = 1432578
FOLDER_ID = 10
CITY = "Владимир"

conn = sqlite3.connect("data/news.db")
cur = conn.cursor()
cur.execute("SELECT text FROM posts WHERE id = ?", (PID,))
row = cur.fetchone()
text = row[0]

region = FOLDER_REGIONS.get(FOLDER_ID, "")
print("=== FOLDER_REGIONS.get(10) ===")
print(repr(region))

prompt = PROMPT_TEMPLATE_CITY.format(city=CITY, region=region, text=text)
print()
print("=== ПОЛНЫЙ ПРОМПТ, КАК ОН УХОДИТ В OLLAMA ===")
print(prompt)

print()
print("=== СЫРОЙ ОТВЕТ МОДЕЛИ (3 раза подряд, проверка на стабильность) ===")
for i in range(3):
    result = _classify_sync(prompt)
    print(f"попытка {i+1}: {result}")
