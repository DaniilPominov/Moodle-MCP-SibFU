# sfu-moodle MCP

Локальный MCP-сервер для еКурсов СФУ (e.sfu-kras.ru, Moodle 5.x).

## Переменные окружения

- `SFU_USERNAME` - логин СФУ
- `SFU_PASSWORD` - пароль СФУ
- `MOODLE_URL` - по умолчанию `https://e.sfu-kras.ru`
- `MOODLE_SERVICE` - по умолчанию `moodle_mobile_app`
- `SFU_MOODLE_CACHE_DIR` - папка кеша индекса (по умолчанию `%LOCALAPPDATA%\sfu-moodle-mcp`)
- `SFU_MOODLE_DOWNLOAD_DIR` - папка загрузок по умолчанию (по умолчанию `%USERPROFILE%\Downloads\sfu-moodle`)

Пароль используется только для получения веб-сервис-токена через `login/token.php`; токен хранится в памяти процесса и не выводится в результатах инструментов.

## Инструменты

- `whoami` - проверка входа и состояния индекса
- `list_courses` - список курсов
- `build_index` - собрать/обновить локальный индекс курсов, разделов и элементов
- `search_index` - быстрый поиск элемента по индексу
- `get_course` - структура курса
- `get_item` - открыть элемент: содержимое, файлы, дедлайны, отзыв, комментарии к ответу, попытки теста; для форума - последние темы
- `get_forum_discussions` - список тем форума и поиск по сообщениям
- `get_forum_discussion` - полный текст темы со всеми сообщениями
- `download_file` - скачать файл Moodle по `url` без вывода токена
- `get_pending_assignments` - незавершённые задания: просроченные, скоро дедлайн, позже, без срока
- `get_quiz_status` - статус тестов, лучшие оценки и сроки
- `get_recent_updates` - изменения в курсах за последние N дней
- `get_study_digest` - сводка: долги, незавершённые тесты, недавние изменения
- `download_course_files` - манифест и скачивание файлов раздела/курса
- `add_submission_file` - добавить локальный файл в ответ на задание (изменяет Moodle, только по явной просьбе)
- `remove_submission_file` - удалить файл из ответа на задание (изменяет Moodle, только по явной просьбе)
- `get_grades` - обзор оценок по всем курсам или детализация по курсу

## CLI

```powershell
$py = "C:\Users\dpomi\.config\opencode\mcp\sfu-moodle\.venv\Scripts\python.exe"
$srv = "C:\Users\dpomi\.config\opencode\mcp\sfu-moodle\server.py"
& $py $srv --check
& $py $srv --build-index
```

## Благодарности

Идеи инструментов дедлайнов, статуса тестов, сводки и скачивания материалов по разделам адаптированы под e.sfu-kras.ru по мотивам проекта [Faixiang/Moodle-MCP](https://github.com/Faixiang/Moodle-MCP) (MIT).
