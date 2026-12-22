# sfu-moodle MCP

Локальный MCP-сервер для еКурсов СФУ (e.sfu-kras.ru, Moodle 5.x).

## Переменные окружения

- `SFU_USERNAME` - логин СФУ
- `SFU_PASSWORD` - пароль СФУ
- `MOODLE_URL` - по умолчанию `https://e.sfu-kras.ru`
- `MOODLE_SERVICE` - по умолчанию `moodle_mobile_app`
- `SFU_MOODLE_CACHE_DIR` - папка кеша индекса (по умолчанию `%LOCALAPPDATA%\sfu-moodle-mcp`)
- `SFU_MOODLE_DOWNLOAD_DIR` - папка загрузок по умолчанию (по умолчанию `%USERPROFILE%\Downloads\sfu-moodle`)
- `SFU_MOODLE_QUIZ_MIN_ATTEMPT_SECONDS` - минимальная длительность попытки теста в секундах (по умолчанию 180)
- `SFU_MOODLE_QUIZ_SECONDS_PER_QUESTION` - минимум секунд на вопрос (по умолчанию 45)
- `SFU_MOODLE_QUIZ_JITTER_SECONDS` - случайная добавка к минимуму, до (по умолчанию 60)
- `SFU_MOODLE_QUIZ_COOLDOWN_SECONDS` - пауза между попытками одного теста (по умолчанию 600)
- `SFU_MOODLE_QUIZ_MAX_ATTEMPTS_PER_DAY` - лимит попыток в день на тест (по умолчанию 2, 0 = без лимита)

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
- `start_quiz_attempt` - начать попытку теста с встроенными паузами (изменяет Moodle)
- `get_quiz_attempt` - вопросы активной попытки и поля для ответов
- `save_quiz_answers` - сохранить ответы без завершения (изменяет Moodle)
- `finish_quiz_attempt` - завершить попытку после минимальной длительности (изменяет Moodle)
- `get_recent_updates` - изменения в курсах за последние N дней
- `get_study_digest` - сводка: долги, незавершённые тесты, недавние изменения
- `download_course_files` - манифест и скачивание файлов раздела/курса
- `add_submission_file` - добавить локальный файл в ответ на задание (изменяет Moodle, только по явной просьбе)
- `remove_submission_file` - удалить файл из ответа на задание (изменяет Moodle, только по явной просьбе)
- `get_notifications` - чтение уведомлений Moodle без отметки о прочтении
- `list_conversations` - список личных и групповых диалогов
- `get_conversation_messages` - чтение сообщений диалога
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
