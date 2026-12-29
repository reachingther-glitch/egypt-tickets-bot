#!/usr/bin/env python3
"""Один проход мониторинга для GitHub Actions.

Не запускает Telegram polling и не хранит Chat ID в публичном репозитории.
Состояние отправленных предложений — только хеши рейсов/минимальная цена.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from bot import (MONTHS_RU, MOSCOW_CODES, Deal, Rule, Settings, Telegram, Travelpayouts,
                 days_in_period, deal_message, escape, limits_text, normalize_link,
                 parse_deals, rub, rules_for)
from hotel_alerts import credentials_enabled, poll_mailbox

LOG = logging.getLogger('egypt_gh_monitor')
HOME = Path(__file__).resolve().parent
STATE_FILE = HOME / 'state' / 'sent_prices.json'
ANY_PRICE = 10 ** 9  # Собираем все цены, порог применяем отдельно: нужны для сводки.
ALERT_AFTER_FAILURES = 3


def get_chat_id() -> int:
    raw = os.environ.get('TELEGRAM_CHAT_ID', '').strip()
    if not raw or not raw.lstrip('-').isdigit():
        raise ValueError('Нужен GitHub Secret TELEGRAM_CHAT_ID (числовой ID вашего Telegram-чата)')
    return int(raw)


def load_history(path: Path = STATE_FILE) -> dict[str, int]:
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict) or data.get('version') != 1:
        raise ValueError('Неподдерживаемый формат state/sent_prices.json')
    offers = data.get('best_prices')
    if not isinstance(offers, dict):
        raise ValueError('Неверный формат best_prices в state/sent_prices.json')
    clean: dict[str, int] = {}
    for key, price in offers.items():
        if not isinstance(key, str) or not isinstance(price, int) or isinstance(price, bool):
            raise ValueError('Повреждена история уведомлений')
        clean[key] = price
    return clean


def save_history(offers: dict[str, int], path: Path = STATE_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {'version': 1, 'best_prices': offers}
    # Атомарное сохранение: состояние не теряется при прерывании записи.
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                     prefix='.sent-', suffix='.tmp', delete=False) as handle:
        tmp = Path(handle.name)
        json.dump(data, handle, ensure_ascii=False, sort_keys=True, indent=2)
        handle.write('\n')
    tmp.replace(path)


def today_now() -> dict[str, date]:
    return {'MOW': datetime.now(ZoneInfo('Europe/Moscow')).date(),
            'EG': datetime.now(ZoneInfo('Africa/Cairo')).date()}


def query_jobs(cfg: Settings, today_by_origin: dict[str, date]) -> list[tuple[Rule, str, bool, date]]:
    jobs = []
    for rule in rules_for(cfg):
        today = today_by_origin['MOW'] if rule.origin in MOSCOW_CODES else today_by_origin['EG']
        if today > rule.end:
            continue
        for day in days_in_period(max(today, rule.start), rule.end):
            for direct in (True, False):
                jobs.append((rule, day, direct, today))
    return jobs


def fetch_one(token: str, task: tuple[Rule, str, bool, date]) -> list[Deal]:
    rule, day, direct, today = task
    # Собственная Session в потоке: не делим requests.Session между потоками.
    api = Travelpayouts(token)
    try:
        payload = api.fetch(rule, day, direct)
        deals = parse_deals(payload, rule, ANY_PRICE, today)
        # Учитываем, что API иногда может вернуть запись с пересадкой на direct=true.
        return [d for d in deals if not direct or d.transfers == 0]
    finally:
        api.session.close()


def scan(cfg: Settings, *, api_fetch=fetch_one,
         today_by_origin: dict[str, date] | None = None,
         max_workers: int = 5) -> tuple[list[Deal], int, int]:
    """Все найденные билеты на нужные даты, без учёта порога цены."""
    jobs = query_jobs(cfg, today_by_origin or today_now())
    if not jobs:
        return [], 0, 0
    offers: dict[str, Deal] = {}
    successes = errors = 0
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_to_job = {pool.submit(api_fetch, cfg.travelpayouts_token, job): job for job in jobs}
        for future in as_completed(future_to_job):
            rule, day, direct, _today = future_to_job[future]
            try:
                found = future.result()
                successes += 1
                for deal in found:
                    old = offers.get(deal.flight_key)
                    if old is None or deal.price < old.price:
                        offers[deal.flight_key] = deal
            except Exception as exc:
                errors += 1
                # Не печатаем запросы/ответы/токены, даже в исключениях.
                LOG.warning('Ошибка Travelpayouts: %s → %s, %s direct=%s (%s)',
                            rule.origin, rule.destination, day, direct,
                            type(exc).__name__)
    if errors and not successes:
        raise RuntimeError('Ни один запрос Travelpayouts не прошёл. Проверьте токен и доступность API.')
    ordered = sorted(offers.values(), key=lambda d: (d.transfers != 0, d.price, d.departure, d.origin))
    return ordered, successes, errors


def check_once(cfg: Settings, tg: Telegram, chat_id: int,
               *, history_path: Path = STATE_FILE, api_fetch=fetch_one,
               today_by_origin: dict[str, date] | None = None) -> dict[str, int]:
    history = load_history(history_path)
    found, successes, errors = scan(cfg, api_fetch=api_fetch, today_by_origin=today_by_origin)
    offers = [d for d in found if d.price < d.rule.max_price]
    sent = 0
    for deal in offers:
        if sent >= cfg.max_alerts_per_check:
            break
        best = history.get(deal.flight_key)
        if best is not None and deal.price >= best:
            continue
        tg.send(chat_id, deal_message(deal))
        history[deal.flight_key] = deal.price
        # После КАЖДОЙ успешной отправки сохраняем файл для последующего git-коммита.
        save_history(history, history_path)
        sent += 1
    LOG.info('Запросов: %s. Ошибок: %s. Билетов на ваши даты: %s. Ниже порога: %s. '
             'Новых уведомлений: %s.', successes, errors, len(found), len(offers), sent)
    for deal in cheapest_by_day(found).values():
        LOG.info('  %s %s: от %s ₽', deal.rule.name, deal.departure.date(), deal.price)
    return {'requests': successes, 'errors': errors, 'matched': len(offers), 'sent': sent}


def cheapest_by_day(deals: list[Deal]) -> dict[tuple[str, date], Deal]:
    best: dict[tuple[str, date], Deal] = {}
    for deal in sorted(deals, key=lambda d: (d.rule.name != 'туда', d.departure.date(), d.price)):
        best.setdefault((deal.rule.name, deal.departure.date()), deal)
    return best


def summary_message(cfg: Settings, deals: list[Deal], errors: int,
                    today_by_origin: dict[str, date]) -> str:
    """Ответ на ручную проверку: самая низкая цена на каждый день, даже выше порога."""
    best = cheapest_by_day(deals)
    lines = ['🔎 <b>Проверил. Самые низкие цены на ваши даты</b>']
    below = 0
    for rule in rules_for(cfg):
        today = today_by_origin['MOW'] if rule.origin in MOSCOW_CODES else today_by_origin['EG']
        if today > rule.end:
            continue
        title = ('Москва → Шарм-эль-Шейх' if rule.name == 'туда' else 'Шарм-эль-Шейх → Москва')
        lines += ['', f'✈️ <b>{title}</b> (порог {rub(rule.max_price)})']
        for iso in days_in_period(max(today, rule.start), rule.end):
            day = date.fromisoformat(iso)
            label = f'{day.day} {MONTHS_RU[day.month]}'
            deal = best.get((rule.name, day))
            if deal is None:
                url = normalize_link(None, rule.origin, rule.destination, day)
                lines.append(f'{label}: в базе нет цен, <a href="{escape(url)}">искать на сайте</a>')
                continue
            stops = 'прямой' if deal.transfers == 0 else f'пересадок: {deal.transfers}'
            mark = ''
            if deal.price < rule.max_price:
                mark, below = '🔥 ', below + 1
            lines.append(f'{mark}{label}: <a href="{escape(deal.link)}">{rub(deal.price)}</a>, {stops}')
    lines += ['', f'Дней с ценой ниже порога: {below}.']
    if errors:
        lines.append(f'⚠️ Часть запросов не прошла: {errors}.')
    lines.append('Цены за одного, в одну сторону, багаж не учтён. Это то, что находили '
                 'пользователи Aviasales за последние 48 часов, на сайте цена может отличаться.')
    return '\n'.join(lines)


def send_summary(cfg: Settings, tg: Telegram, chat_id: int, *, api_fetch=fetch_one,
                 today_by_origin: dict[str, date] | None = None) -> None:
    today = today_by_origin or today_now()
    if not query_jobs(cfg, today):
        tg.send(chat_id, 'Даты поездки прошли, искать больше нечего.')
        return
    deals, _successes, errors = scan(cfg, api_fetch=api_fetch, today_by_origin=today)
    tg.send(chat_id, summary_message(cfg, deals, errors, today))


def push_history() -> None:
    """Сразу сохраняем историю в репозиторий, чтобы следующий запуск не прислал повторы."""
    def git(*args: str, check: bool = True) -> int:
        return subprocess.run(['git', *args], cwd=HOME, check=check).returncode

    files = [f for f in ('state/sent_prices.json', 'state/hotel_email_ids.json') if (HOME / f).is_file()]
    if files:
        git('add', '--', *files)
    if git('diff', '--cached', '--quiet', check=False) != 0:
        git('-c', 'user.name=github-actions[bot]',
            '-c', 'user.email=41898282+github-actions[bot]@users.noreply.github.com',
            'commit', '-q', '-m', 'Сохранить историю цен и отельных оповещений [skip ci]')
    # Коммит мог остаться с прошлого круга, если тогда не прошёл push.
    if git('diff', '--quiet', '@{upstream}', 'HEAD', check=False) != 0:
        git('-c', 'user.name=github-actions[bot]',
            '-c', 'user.email=41898282+github-actions[bot]@users.noreply.github.com',
            'pull', '-q', '--rebase')
        git('push', '-q')


def notify(tg: Telegram, chat_id: int, message: str) -> None:
    """Служебное сообщение: если Telegram недоступен, дежурство не прерываем."""
    try:
        tg.send(chat_id, message)
    except Exception as exc:
        LOG.warning('Не удалось написать в Telegram: %s', exc)


def request_next_watch() -> None:
    """Просим workflow запустить следующее дежурство (шаг «Запустить следующее дежурство»)."""
    output = os.environ.get('GITHUB_OUTPUT')
    if output:
        with open(output, 'a', encoding='utf-8') as handle:
            handle.write('next=true\n')


def watch(cfg: Settings, tg: Telegram, chat_id: int, minutes: int, *, check, persist=push_history,
          sleep=time.sleep, clock=time.monotonic, today=today_now) -> int:
    """Дежурство: проверки каждые CHECK_INTERVAL_MINUTES, пока не выйдет время запуска.

    GitHub запускает расписание редко и нерегулярно, поэтому один запуск
    делает много проверок подряд, а не одну. Сбои дежурство не прерывают:
    бот один раз предупреждает о них и сообщает, когда всё снова заработало.
    """
    deadline = clock() + minutes * 60
    done = failed_in_row = 0
    while query_jobs(cfg, today()):
        try:
            check()
            if failed_in_row >= ALERT_AFTER_FAILURES:
                notify(tg, chat_id, '✅ Проверки снова проходят, дежурю дальше.')
            failed_in_row = 0
        except Exception as exc:
            failed_in_row += 1
            LOG.error('Проверка не удалась (%s подряд): %s', failed_in_row, exc)
            if failed_in_row == ALERT_AFTER_FAILURES:
                notify(tg, chat_id, f'⚠️ {failed_in_row} проверки подряд не прошли, цены сейчас не вижу. '
                                    'Продолжаю пробовать. Подробности в журнале GitHub Actions.')
        done += 1
        try:
            persist()
        except (subprocess.CalledProcessError, OSError) as exc:
            LOG.warning('Историю пока не удалось сохранить: %s', type(exc).__name__)
        if clock() + cfg.interval_seconds > deadline:
            break
        sleep(cfg.interval_seconds)
    else:
        LOG.info('Даты поездки прошли, дежурить больше незачем.')
    LOG.info('Дежурство закончено, проверок: %s.', done)
    return done


def test_telegram(tg: Telegram, chat_id: int, cfg: Settings) -> None:
    outbound, inbound = rules_for(cfg)
    tg.send(chat_id,
            '✅ <b>Тест успешен! GitHub подключён.</b>\n\n'
            f'⏱ Во время дежурства (watch) проверка каждые {cfg.interval_seconds // 60} мин.\n'
            f'✈️ Москва → Шарм-эль-Шейх: {outbound.start:%d.%m.%Y}–{outbound.end:%d.%m.%Y}.\n'
            f'✈️ Шарм-эль-Шейх → Москва: {inbound.start:%d.%m.%Y}–{inbound.end:%d.%m.%Y}.\n'
            f'🏨 Отели OnlineTours: {"включены" if credentials_enabled() else "выключены, почта не подключена"}.\n'
            f'💰 Сообщение о цене строго ниже: {limits_text(cfg)}.\n'
            '🧳 Зарегистрированный багаж Travelpayouts Data API не подтверждает.\n\n'
            'Это ТЕСТ связи с Telegram, а не найденный билет.')


def check_all(cfg: Settings, tg: Telegram, chat_id: int) -> None:
    # Два независимых механизма: авиабилеты по API Travelpayouts; отельные
    # уведомления только из писем OnlineTours и лишь после настройки почты.
    errors = []
    try:
        check_once(cfg, tg, chat_id)
    except Exception as exc:
        LOG.error('Авиабилеты: %s: %s', type(exc).__name__, exc)
        errors.append('Не удалось проверить авиабилеты')
    if not credentials_enabled():
        LOG.info('Отели: email-подписки OnlineTours ещё не подключены — пропуск.')
    elif datetime.now(ZoneInfo('Africa/Cairo')).date() > date(2027, 1, 5):
        LOG.info('Период отелей 29.12.2026–05.01.2027 закончился; пропуск.')
    else:
        try:
            stat = poll_mailbox(lambda message: tg.send(chat_id, message))
            LOG.info('Отели: %s', stat)
        except Exception as exc:
            LOG.error('Отели: %s', type(exc).__name__)
            errors.append('Не удалось проверить почту OnlineTours')
    if errors:
        raise RuntimeError('; '.join(errors))


def main() -> int:
    parser = argparse.ArgumentParser(description='Монитор авиабилетов Travelpayouts для GitHub Actions')
    parser.add_argument('--mode', choices=('check', 'watch', 'test'), default='check',
                        help='check: сводка цен сейчас; watch: дежурство; test: связь с Telegram')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')
    cfg = Settings.from_env()
    chat_id = get_chat_id()
    tg = Telegram(cfg.telegram_token)
    if args.mode == 'test':
        test_telegram(tg, chat_id, cfg)
        LOG.info('Тестовое сообщение отправлено.')
        return 0
    if args.mode == 'check':
        send_summary(cfg, tg, chat_id)
        LOG.info('Сводка отправлена.')
        return 0
    minutes = int(os.environ.get('WATCH_MINUTES', '330'))
    if not 30 <= minutes <= 340:
        # Слишком короткое дежурство перезапускало бы само себя без остановки.
        raise ValueError('WATCH_MINUTES: допустимо от 30 до 340')
    if os.environ.get('GITHUB_EVENT_NAME') == 'workflow_dispatch':
        last_day = max(rule.end for rule in rules_for(cfg))
        tg.send(chat_id, f'👀 Дежурю без перерыва до {last_day:%d.%m.%Y}, проверка каждые '
                         f'{cfg.interval_seconds // 60} мин. Напишу, если цена ниже: {limits_text(cfg)}.')
    watch(cfg, tg, chat_id, minutes, check=lambda: check_all(cfg, tg, chat_id))
    if query_jobs(cfg, today_now()):
        request_next_watch()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
