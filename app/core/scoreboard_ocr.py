import csv
import re
import os
import subprocess
import time
from collections import Counter, deque
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage, QPainter

from app.core.media_probe import FFMPEG_PATH, PROJECT_ROOT


TESSERACT_PATH = Path(
    r"C:\Program Files\Tesseract-OCR\tesseract.exe"
)

DIGIT_PATTERN = re.compile(r"[0-9Oo]")

# Ограничиваем параллелизм Tesseract и делаем короткую паузу между
# распознаваниями, чтобы снизить продолжительную нагрузку на CPU.
OCR_IDLE_DELAY_SECONDS = 0.04


def _prepare_digit_crop(frame_path, row_name, variant="primary"):
    """Готовит область цифры; alternate использует бинаризацию для перепроверки."""
    image = QImage(str(frame_path))
    if image.isNull():
        raise ValueError(f"Не удалось открыть изображение: {frame_path}")

    width = image.width()
    height = image.height()

    x = round(width * 0.36)
    crop_width = round(width * 0.25)
    if row_name == "top":
        y = round(height * 0.12)
        crop_height = round(height * 0.28)
    else:
        y = round(height * 0.40)
        crop_height = round(height * 0.30)

    digit_crop = image.copy(x, y, crop_width, crop_height)
    if digit_crop.isNull():
        raise ValueError(f"Не удалось вырезать {row_name} цифру")

    if variant == "alternate":
        # Второй вариант сохраняет исходные пропорции и убирает полутона.
        # Бинаризация выполняется на небольшом исходном фрагменте,
        # до увеличения, чтобы не создавать лишние пиксельные артефакты.
        digit_crop = digit_crop.convertToFormat(QImage.Format.Format_Grayscale8)
        for py in range(digit_crop.height()):
            for px in range(digit_crop.width()):
                value = digit_crop.pixelColor(px, py).value()
                digit_crop.setPixelColor(
                    px, py, QColor(255, 255, 255) if value >= 145
                    else QColor(0, 0, 0)
                )

        scaled = digit_crop.scaled(
            850,
            950,
            Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.FastTransformation,
        )
    else:
        scaled = digit_crop.scaled(
            850,
            950,
            Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )

    padded = QImage(1050, 1150, QImage.Format.Format_Grayscale8)
    padded.fill(0)
    painter = QPainter(padded)
    painter.drawImage(100, 100, scaled)
    painter.end()

    crop_path = frame_path.with_name(
        f"_{frame_path.stem}_{row_name}_{variant}_ocr.png"
    )
    if not padded.save(str(crop_path), "PNG"):
        raise OSError(f"Не удалось сохранить временный кадр: {crop_path}")
    return crop_path


def _run_tesseract_digit(image_path, psm):
    command = [
        str(TESSERACT_PATH),
        str(image_path),
        "stdout",
        "--psm", str(psm),
        "-c", "tessedit_char_whitelist=0123456789Oo",
        "-c", "classify_bln_numeric_mode=1",
    ]
    ocr_env = os.environ.copy()
    ocr_env["OMP_THREAD_LIMIT"] = "1"
    ocr_env["OMP_NUM_THREADS"] = "1"

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=5,
        check=False,
        env=ocr_env,
        creationflags=getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0),
    )
    # Небольшой интервал уменьшает долю времени, когда CPU занят
    # непрерывными запусками OCR. Точность и частота кадров не меняются.
    time.sleep(OCR_IDLE_DELAY_SECONDS)
    if result.returncode != 0:
        error_text = (result.stderr or "").strip()
        raise RuntimeError(
            error_text or f"Tesseract exit code {result.returncode}"
        )

    raw = (result.stdout or "").strip().replace("\n", "")
    matches = DIGIT_PATTERN.findall(raw)
    if not matches:
        return None, raw

    # Иногда Tesseract захватывает соседний артефакт и выдаёт, например,
    # «41». Для одиночной цифры берём последний распознанный символ.
    character = matches[-1].lower()
    digit = 0 if character == "o" else int(character)
    return digit, raw


def _read_digit(frame_path, row_name, variant="primary"):
    """Распознаёт цифру; alternate применяется только для сомнительных переходов."""
    crop_path = None
    raw_parts = []
    try:
        crop_path = _prepare_digit_crop(frame_path, row_name, variant)

        if variant == "alternate":
            # На резервном проходе сравниваем три режима. При разногласии
            # не выбираем случайный ответ — возвращаем None.
            results = []
            for psm in (10, 13, 8):
                digit, raw = _run_tesseract_digit(crop_path, psm)
                raw_parts.append(f"psm{psm}={raw}")
                if digit is not None:
                    results.append(digit)
            if not results:
                return None, "; ".join(raw_parts), ""
            counts = Counter(results)
            digit, count = counts.most_common(1)[0]
            if count >= 2:
                return digit, "; ".join(raw_parts), ""
            return None, "; ".join(raw_parts) + "; нет согласия режимов", ""

        digit, raw = _run_tesseract_digit(crop_path, 10)
        raw_parts.append(f"psm10={raw}")
        if digit is not None:
            return digit, "; ".join(raw_parts), ""

        fallback, fallback_raw = _run_tesseract_digit(crop_path, 8)
        raw_parts.append(f"psm8={fallback_raw}")
        return fallback, "; ".join(raw_parts), ""
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
        return None, "; ".join(raw_parts), str(error)
    finally:
        if crop_path is not None:
            try:
                crop_path.unlink(missing_ok=True)
            except OSError:
                pass


def _read_score_digits_debug(frame_path, variant="primary", rows=("top", "bottom")):
    """Распознаёт выбранные цифры и сохраняет диагностический текст."""
    top = bottom = None
    top_raw = bottom_raw = ""
    top_error = bottom_error = ""

    if "top" in rows:
        top, top_raw, top_error = _read_digit(frame_path, "top", variant)
    if "bottom" in rows:
        bottom, bottom_raw, bottom_error = _read_digit(frame_path, "bottom", variant)

    raw_text = f"Верх: [{top_raw}] | Низ: [{bottom_raw}]"
    errors = [error for error in (top_error, bottom_error) if error]
    error_text = " | ".join(errors)

    if top is not None and top > 20:
        top = None
    if bottom is not None and bottom > 20:
        bottom = None

    return top, bottom, raw_text, error_text


def _read_score_debug(frame_path):
    top, bottom, raw_text, error_text = _read_score_digits_debug(frame_path)
    if top is None or bottom is None:
        return None, raw_text, error_text
    return (top, bottom), raw_text, error_text


def _read_score(frame_path):
    score, _, _ = _read_score_debug(frame_path)
    return score


def _vote_score(recent_reads):
    """Подтверждает последнее наблюдаемое значение, не удерживая устаревший счёт."""
    valid_reads = [
        (timestamp, score)
        for timestamp, score in recent_reads
        if score[0] is not None and score[1] is not None
    ]
    if len(valid_reads) < 2:
        return None, [], 0, len(valid_reads)

    # Приоритет у последнего распознанного счёта: после реального гола
    # старое значение ещё несколько секунд может оставаться в окне.
    latest_score = valid_reads[-1][1]
    latest_time = valid_reads[-1][0]
    supporting_times = [
        timestamp
        for timestamp, score in valid_reads
        if score == latest_score and latest_time - timestamp <= 5.0
    ]
    count = len(supporting_times)

    if count < 2:
        return None, supporting_times, count, len(valid_reads)

    return latest_score, supporting_times, count, len(valid_reads)


def find_score_changes(video_path, duration_seconds):
    """Распознаёт изменение счёта и сохраняет диагностику каждого OCR-кадра."""
    if not TESSERACT_PATH.is_file():
        return [], (
            "Tesseract не найден по пути "
            f"{TESSERACT_PATH}. Проверь установку OCR."
        )

    if not FFMPEG_PATH.is_file():
        return [], "Не найден FFmpeg. Проверь папку tools/ffmpeg/bin."

    video_path = Path(video_path)
    candidates = []

    diagnostic_dir = (
        PROJECT_ROOT / "reports" / "scoreboard_diagnostics" / video_path.stem
    )
    try:
        diagnostic_dir.mkdir(parents=True, exist_ok=True)
        for old_file in diagnostic_dir.glob("score_*.png"):
            old_file.unlink()
        for old_file in diagnostic_dir.glob("_score_*_ocr.png"):
            old_file.unlink()
        for old_file in diagnostic_dir.glob("ocr_results.csv"):
            old_file.unlink()
        for old_file in diagnostic_dir.glob("scoreboard_events.csv"):
            old_file.unlink()
        for old_file in diagnostic_dir.glob("scoreboard_candidates.csv"):
            old_file.unlink()
    except OSError as error:
        return [], f"Не удалось создать папку диагностики OCR: {error}"

    frame_pattern = str(diagnostic_dir / "score_%06d.png")
    filter_chain = (
        "fps=1,"
        "crop=trunc(iw*0.045/2)*2:"
        "trunc(ih*0.08/2)*2:"
        "trunc(iw*0.12/2)*2:"
        "trunc(ih*0.048/2)*2,"
        "scale=iw*8:ih*8:flags=neighbor,"
        "format=gray,"
        "eq=contrast=1.8:brightness=0.04"
    )
    command = [
        str(FFMPEG_PATH),
        "-hide_banner",
        "-loglevel", "error",
        "-filter_threads", "1",
        "-threads", "1",
        "-i", str(video_path),
        "-vf", filter_chain,
        "-an",
        "-y",
        frame_pattern,
    ]

    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as error:
        return [], f"Не удалось извлечь кадры для OCR: {error}"

    if result.returncode != 0:
        details = (result.stderr or "").strip()[-1000:]
        return [], "FFmpeg не смог подготовить фрагмент табло." + (
            f"\n{details}" if details else ""
        )

    frame_paths = sorted(diagnostic_dir.glob("score_*.png"))
    if not frame_paths:
        return [], "Не удалось извлечь кадры для распознавания табло."

    confirmed_score = None
    confirmed_time = None
    # Храним последние 7 секунд; голосуем за полную пару счёта,
    # а не за верхнюю и нижнюю цифры независимо.
    recent_reads = deque(maxlen=7)
    score_observations = {}
    last_retry_score = None
    diagnostic_rows = []
    decision_rows = []

    for frame_index, frame_path in enumerate(frame_paths):
        timestamp = float(frame_index)
        if timestamp >= duration_seconds:
            break

        top_digit, bottom_digit, raw_text, ocr_error = (
            _read_score_digits_debug(frame_path)
        )
        score = (
            (top_digit, bottom_digit)
            if top_digit is not None and bottom_digit is not None
            else None
        )
        diagnostic_rows.append([
            f"{timestamp:.1f}",
            str(frame_path.name),
            raw_text.replace("\n", " | "),
            "" if score is None else f"{score[0]}:{score[1]}",
            ocr_error,
        ])

        previous_confirmed = (
            "" if confirmed_score is None
            else f"{confirmed_score[0]}:{confirmed_score[1]}"
        )
        decision = "не распознано" if score is None else "ожидает подтверждения"
        decision_detail = ocr_error

        recent_reads.append((timestamp, (top_digit, bottom_digit)))
        voted_score, supporting_times, vote_count, vote_total = _vote_score(
            recent_reads
        )

        # Если подтверждённый счёт уже известен, перепроверяем только те
        # цифры, которые образуют невозможный переход. Обычные кадры
        # проходят прежний быстрый OCR без дополнительных запусков.
        if confirmed_score is not None and voted_score is not None:
            delta_top = voted_score[0] - confirmed_score[0]
            delta_bottom = voted_score[1] - confirmed_score[1]
            transition_is_valid = (
                (delta_top == 0 and delta_bottom == 0)
                or (delta_top == 1 and delta_bottom == 0)
                or (delta_top == 0 and delta_bottom == 1)
            )
            # Резервный OCR запускается один раз на каждое новое ошибочное
            # значение, а не каждую секунду, пока оно остаётся в окне голосования.
            if not transition_is_valid and voted_score != last_retry_score:
                last_retry_score = voted_score
                rows_to_retry = []
                if delta_top != 0:
                    rows_to_retry.append("top")
                if delta_bottom != 0:
                    rows_to_retry.append("bottom")

                alt_top, alt_bottom, alt_raw, alt_error = (
                    _read_score_digits_debug(
                        frame_path,
                        variant="alternate",
                        rows=tuple(rows_to_retry),
                    )
                )
                if "top" in rows_to_retry and alt_top is not None:
                    top_digit = alt_top
                if "bottom" in rows_to_retry and alt_bottom is not None:
                    bottom_digit = alt_bottom

                if rows_to_retry:
                    score = (
                        (top_digit, bottom_digit)
                        if top_digit is not None and bottom_digit is not None
                        else None
                    )
                    recent_reads[-1] = (
                        timestamp,
                        (top_digit, bottom_digit),
                    )
                    raw_text = (
                        f"{raw_text} | резервная проверка: {alt_raw}"
                    )
                    if alt_error:
                        ocr_error = " | ".join(
                            part for part in (ocr_error, alt_error) if part
                        )
                    diagnostic_rows[-1][2] = raw_text.replace("\n", " | ")
                    diagnostic_rows[-1][3] = (
                        "" if score is None else f"{score[0]}:{score[1]}"
                    )
                    diagnostic_rows[-1][4] = ocr_error

                    voted_score, supporting_times, vote_count, vote_total = (
                        _vote_score(recent_reads)
                    )

        # Храним распознанные полные значения на протяжении всего матча.
        # Это позволяет восстановить промежуточный счёт, если один переход
        # не удалось подтвердить в моменте, но он был хотя бы раз замечен.
        if score is not None:
            score_observations.setdefault(score, []).append(timestamp)

        vote_time = None
        if voted_score is not None:
            vote_time = supporting_times[0]

        vote_description = (
            f"Счёт {voted_score[0]}:{voted_score[1]} "
            f"({vote_count}/{vote_total})"
            if voted_score is not None
            else f"Нет двух одинаковых полных чтений ({vote_total} доступных)"
        )

        # Для времени события используем первое распознанное появление нового
        # счёта, а не более поздний момент, когда голосование набрало два чтения.
        observed_event_time = vote_time
        if voted_score is not None and vote_time is not None:
            earlier_observations = [
                value for value in score_observations.get(voted_score, [])
                if (confirmed_time or 0.0) < value <= vote_time
            ]
            if earlier_observations:
                observed_event_time = min(earlier_observations)

        if voted_score is None:
            decision = "ожидание подтверждения цифр"
            decision_detail = (
                f"{vote_description}; требуется два одинаковых полных "
                "чтения счёта в пределах 5 секунд"
            )
        elif voted_score == confirmed_score:
            decision = "подтверждён прежний счёт"
            decision_detail = (
                f"Счёт {voted_score[0]}:{voted_score[1]} остаётся без изменений; "
                f"{vote_description}"
            )
            # confirmed_time намеренно не обновляем: это время последнего
            # изменения счёта, а не время последнего стабильного кадра.
        else:
            if confirmed_score is None:
                confirmed_score = voted_score
                confirmed_time = vote_time
                decision = "подтверждено начальное значение"
                decision_detail = (
                    f"Начальный счёт {voted_score[0]}:{voted_score[1]}; "
                    f"{vote_description}"
                )
            else:
                arg_delta = voted_score[0] - confirmed_score[0]
                opponent_delta = voted_score[1] - confirmed_score[1]
                total_delta = arg_delta + opponent_delta

                # Принимаем только соседний футбольный счёт. Это отсекает
                # устойчивые, но невозможные OCR-ошибки вроде 4:4.
                valid_increase = (
                    arg_delta >= 0
                    and opponent_delta >= 0
                    and total_delta == 1
                    and (
                        (arg_delta == 1 and opponent_delta == 0)
                        or (arg_delta == 0 and opponent_delta == 1)
                    )
                )

                if valid_increase:
                    decision = "ПЕРЕХОД ПРИНЯТ"
                    decision_detail = (
                        f"Изменение {confirmed_score[0]}:{confirmed_score[1]} "
                        f"→ {voted_score[0]}:{voted_score[1]}; "
                        f"{vote_description}"
                    )
                    old_text = f"{confirmed_score[0]}:{confirmed_score[1]}"
                    new_text = f"{voted_score[0]}:{voted_score[1]}"
                    interval_start = confirmed_time or 0.0
                    interval_end = observed_event_time
                    interval_text = (
                        f"; интервал подтверждения "
                        f"{int(interval_start // 60):02d}:"
                        f"{int(interval_start % 60):02d}–"
                        f"{int(interval_end // 60):02d}:"
                        f"{int(interval_end % 60):02d}"
                    )

                    candidates.append({
                        "timestamp": observed_event_time,
                        "duration": duration_seconds,
                        "kind": (
                            f"Гол: счёт ARG {old_text} → {new_text}"
                            f"{interval_text}"
                        ),
                        "start": max(0.0, observed_event_time - 18.0),
                        "end": min(duration_seconds, observed_event_time + 18.0),
                        "source": "scoreboard",
                        "goal_count": 1,
                        "score_interval_start": interval_start,
                        "score_interval_end": interval_end,
                    })
                    confirmed_score = voted_score
                    confirmed_time = observed_event_time
                    last_retry_score = None
                else:
                    # Если оба соперника успели забить по голу между двумя
                    # устойчивыми счётами, ищем реально замеченный OCR
                    # промежуточный счёт и восстанавливаем оба перехода.
                    recovery_path = []
                    if (
                        arg_delta == 1
                        and opponent_delta == 1
                        and vote_time is not None
                    ):
                        possible_intermediates = [
                            (confirmed_score[0] + 1, confirmed_score[1]),
                            (confirmed_score[0], confirmed_score[1] + 1),
                        ]
                        observed_intermediates = []
                        for intermediate in possible_intermediates:
                            times = [
                                value for value in score_observations.get(intermediate, [])
                                if (confirmed_time or 0.0) < value <= vote_time
                            ]
                            if times:
                                observed_intermediates.append((min(times), intermediate))

                        if observed_intermediates:
                            intermediate_time, intermediate_score = min(
                                observed_intermediates, key=lambda item: item[0]
                            )
                            recovery_path = [
                                (intermediate_score, intermediate_time),
                                (voted_score, observed_event_time),
                            ]

                    if recovery_path:
                        for next_score, event_time in recovery_path:
                            old_score = confirmed_score
                            old_text = f"{old_score[0]}:{old_score[1]}"
                            new_text = f"{next_score[0]}:{next_score[1]}"
                            interval_start = confirmed_time or 0.0
                            interval_text = (
                                f"; интервал подтверждения "
                                f"{int(interval_start // 60):02d}:"
                                f"{int(interval_start % 60):02d}–"
                                f"{int(event_time // 60):02d}:"
                                f"{int(event_time % 60):02d}"
                            )
                            candidates.append({
                                "timestamp": event_time,
                                "duration": duration_seconds,
                                "kind": (
                                    f"Гол: счёт ARG {old_text} → {new_text}"
                                    f"{interval_text}; восстановлено по истории OCR"
                                ),
                                "start": max(0.0, event_time - 18.0),
                                "end": min(duration_seconds, event_time + 18.0),
                                "source": "scoreboard",
                                "goal_count": 1,
                                "score_interval_start": interval_start,
                                "score_interval_end": event_time,
                            })
                            confirmed_score = next_score
                            confirmed_time = event_time

                        last_retry_score = None
                        decision = "ПЕРЕХОДЫ ВОССТАНОВЛЕНЫ ПО ИСТОРИИ OCR"
                        decision_detail = (
                            f"Восстановлена последовательность до "
                            f"{voted_score[0]}:{voted_score[1]}; "
                            f"{vote_description}"
                        )
                    else:
                        decision = "переход отклонён"
                        decision_detail = (
                            f"Недопустимый переход "
                            f"{confirmed_score[0]}:{confirmed_score[1]} → "
                            f"{voted_score[0]}:{voted_score[1]} "
                            f"(дельта {arg_delta:+d}:{opponent_delta:+d}); "
                            f"{vote_description}. Подтверждённый счёт сохранён."
                        )

        decision_rows.append([
            f"{timestamp:.1f}", raw_text.replace("\n", " | "),
            previous_confirmed,
            "" if score is None else f"{score[0]}:{score[1]}",
            decision, decision_detail,
        ])

    try:
        with (diagnostic_dir / "ocr_results.csv").open(
            "w", newline="", encoding="utf-8-sig"
        ) as csv_file:
            writer = csv.writer(csv_file, delimiter=";")
            writer.writerow([
                "Время видео, сек",
                "Изображение",
                "Ответ Tesseract (отдельные цифры)",
                "Распознанный счёт",
                "Ошибка OCR",
            ])
            writer.writerows(diagnostic_rows)
    except OSError as error:
        return candidates, (
            "Распознавание завершено, но не удалось сохранить журнал OCR: "
            f"{error}"
        )

    try:
        with (diagnostic_dir / "scoreboard_events.csv").open(
            "w", newline="", encoding="utf-8-sig"
        ) as csv_file:
            writer = csv.writer(csv_file, delimiter=";")
            writer.writerow([
                "Время видео, сек",
                "Ответ Tesseract",
                "Счёт до проверки",
                "Текущий счёт",
                "Решение алгоритма",
                "Пояснение",
            ])
            writer.writerows(decision_rows)

        with (diagnostic_dir / "scoreboard_candidates.csv").open(
            "w", newline="", encoding="utf-8-sig"
        ) as csv_file:
            writer = csv.writer(csv_file, delimiter=";")
            writer.writerow([
                "Время события, сек",
                "Тип события",
                "Начало фрагмента, сек",
                "Конец фрагмента, сек",
                "Количество голов",
            ])
            for candidate in candidates:
                writer.writerow([
                    f"{candidate['timestamp']:.1f}",
                    candidate["kind"],
                    f"{candidate['start']:.1f}",
                    f"{candidate['end']:.1f}",
                    candidate["goal_count"],
                ])
    except OSError as error:
        return candidates, (
            "Распознавание завершено, но не удалось сохранить "
            f"журнал решений OCR: {error}"
        )

    return candidates, None
