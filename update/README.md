# Інструкція з використання update_oldmaps.py

Скрипт `update_oldmaps.py` призначений для автоматичного оновлення бази даних історичних карт з сайту [oldmaps.com.ua](https://oldmaps.com.ua/) та її збереження у єдиний файл **GeoPackage** (`data/oldmaps.gpkg`).

---

## 📋 Основні можливості

- **Повний цикл оновлення**: Автоматичне вилучення локацій $\rightarrow$ вилучення Leaflet JS-шарів $\rightarrow$ HTTP-сканування меж тайлів $\rightarrow$ генерація векторних контурів покриття (`tile_footprints`).
- **Єдине джерело даних**: Запис усіх метаданих, таблиць локацій/шарів та векторних полігонів покриття в один GeoPackage (`.gpkg`).
- **Інкрементальне оновлення**: Пропуск вже оброблених і незмінних карт та локацій (заощаджує час та мережевий трафік).
- **Вибірковий перезапис**: Можливість примусового перезапису конкретного міста/сторінки або окремого URL тайлів.
- **Експорт у JSON**: Збереження зворотно-сумісного файлу `leaflet_layers.json` за потреби.

---

## 🛠 Вимоги та середовище

Для запуску потрібен Python 3.9+ та такі модулі:
- **`sqlite3`** (вбудований у Python)
- **`osgeo.ogr` / GDAL** (стандартне середовище OSGeo4W або Python з установленим gdal)
- **`requests` / `urllib`**

---

## ⚙️ Параметри командного рядка (CLI)

| Параметр | Тип | Опис |
| :--- | :--- | :--- |
| `--gpkg-path` | `Path` | Шлях до підсумкового GeoPackage файлу (за замовчуванням: `data/oldmaps.gpkg`). |
| `--from-json` | `Path` | Імпорт/міграція даних з існуючого `leaflet_layers.json` без повторного сканування сайту. |
| `--export-json` | `flag` | Експорт результуючої бази у формат `leaflet_layers.json` після завершення. |
| `--json-export-path` | `Path` | Шлях для експорту JSON (за замовчуванням: `data/leaflet_layers.json`). |
| `--force` | `flag` | Примусовий повний перезапис та пересканування **всіх** локацій і шарів. |
| `--overwrite-location` | `string` | Примусове оновлення конкретної локації (можна вказувати декілька разів, наприклад: `--overwrite-location "Біла Церква"`). |
| `--overwrite-url` | `string` | Примусове оновлення конкретного `tile_url` тайлів. |
| `--limit-pages` | `int` | Обмеження обробки першими $N$ сторінками (зручно для тестування). |
| `--skip-locations` | `flag` | Пропустити парсинг списку сторінок із сайту (використати існуючі в GeoPackage). |
| `--skip-bounds` | `flag` | Пропустити тривале HTTP-сканування меж тайлів. |
| `--scan-zoom` | `int` | Рівень зуму для HTTP-пробування меж (за замовчуванням: `13`). |
| `--workers` | `int` | Кількість паралельних потоків для HTTP-сканування (за замовчуванням: `16`). |
| `--timeout` | `float` | Таймаут HTTP-запиту в секундах (за замовчуванням: `8.0`). |

---

## 💡 Приклади використання (Сценарії)

### Сценарій 1: Повне автоматичне оновлення з сайту (За замовчуванням)
Запускає повний цикл оновлення для всіх сторінок з сайту oldmaps.com.ua. Нові карти будуть проскановані, а вже наявні в GeoPackage — пропущені.

```bash
python update/update_oldmaps.py
```

---

### Сценарій 2: Первинний імпорт/міграція з існуючого `leaflet_layers.json`
Швидке створення або оновлення `oldmaps.gpkg` на основі вже готового файлу JSON без HTTP-запитів до тайлових серверів.

```bash
python update/update_oldmaps.py --from-json data/leaflet_layers.json --skip-bounds
```

---

### Сценарій 3: Додавання нових карт з одночасним оновленням `leaflet_layers.json`
Сканує сайт на наявність нових карт, зберігає їх у `oldmaps.gpkg` та додатково експортує оновлений `leaflet_layers.json`.

```bash
python update/update_oldmaps.py --export-json
```

---

### Сценарій 4: Примусове оновлення конкретного міста/локації
Якщо для певного міста (наприклад, "Біла Церква" або "Київ") додалися нові карти або змінилися межі, можна оновити тільки його:

```bash
python update/update_oldmaps.py --overwrite-location "Біла Церква"
```

Також можна вказувати посилання на сторінку:
```bash
python update/update_oldmaps.py --overwrite-location "https://oldmaps.com.ua/bilatserkva"
```

---

### Сценарій 5: Примусовий перезапис конкретного тайлового URL
Якщо змінилося покриття для конкретного шару тайлів:

```bash
python update/update_oldmaps.py --overwrite-url "https://s.oldmaps.dp.ua/maps/bilatserkva/1835/Z{z}/{y}/{x}.png"
```

---

### Сценарій 6: Швидка перевірка нових шарів без сканування меж тайлів
Витягує списки нових локацій та JS-шарів із сайту, але пропускає тривалу перевірку HTTP-тайлів:

```bash
python update/update_oldmaps.py --skip-bounds
```

---

### Сценарій 7: Тестовий запуск на 2 сторінках
Зручно для швидкої перевірки роботи скрипта на обмеженій кількості сторінок:

```bash
python update/update_oldmaps.py --limit-pages 2 --workers 8
```

---

### Сценарій 8: Повний примусовий перезапис усього каталогу
Використовується, якщо потрібно повністю перестворити базу з нуля з переперевіркою кожного тайлового шару:

```bash
python update/update_oldmaps.py --force
```

---

## 🗄 Структура підсумкового GeoPackage (`oldmaps.gpkg`)

Файл `data/oldmaps.gpkg` містить такі таблиці та шари:

1. **`metadata`** (Атрибутивна таблиця)
   - `key` (TEXT PRIMARY KEY)
   - `value` (TEXT)
   - *Ключі*: `file_version` (наприклад, `202607240`), `version_date`, `version_sequence`, `updated_at`, `total_pages`, `total_layers`.

2. **`pages`** (Атрибутивна таблиця локацій)
   - `page_url` (TEXT PRIMARY KEY) — посилання на сторінку міста.
   - `name` (TEXT) — назва міста/локації.
   - `center_lat`, `center_lng` (REAL) — координати центру карти.
   - `zoom` (INTEGER) — початковий рівень зуму.
   - `center_variable` (TEXT) — назва змінної центру в JS.
   - `layers_count` (INTEGER) — кількість шарів.
   - `order_index` (INTEGER) — порядок у списку.

3. **`layers`** (Атрибутивна таблиця шарів)
   - `id` (TEXT PRIMARY KEY) — унікальний ID шару (`page_url#tile_url`).
   - `page_url` (TEXT FK) — посилання на локацію.
   - `name` (TEXT) — назва шару.
   - `label_html` (TEXT) — HTML-розмітка назви.
   - `tile_url` (TEXT UNIQUE) — URL-шаблон тайлів.
   - `year` (INTEGER) — рік карти.
   - `attribution` (TEXT) — копірайт / джерело.
   - `custom_max_zoom`, `max_zoom` (INTEGER) — максимальний зум.
   - `bounds_json` (TEXT) — JSON-об'єкт сканованих меж тайлів та BBOX.

4. **`tile_footprints`** (Векторний шар EPSG:3857)
   - `geom` (MultiPolygon) — векторний контур покриття карти.
   - `tile_url` (TEXT) — прив'язка до тайлового URL.
   - `page_url` (TEXT) — прив'язка до сторінки.
   - `layer_name` (TEXT) — назва шару.
   - `year` (INTEGER) — рік карти.

---

## 📚 Додаткові інструкції

- **[GENERATE_TILE_PYRAMID.md](GENERATE_TILE_PYRAMID.md)** — Детальна інструкція з генерації тайлових пірамід Zoom 8–12 та маршрутизаторів `tile_router.json` за допомогою `generate_tile_pyramid.py`.

