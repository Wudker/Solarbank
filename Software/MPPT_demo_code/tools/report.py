"""RTT log → CSV and an Excel workbook with measured inputs and per-trial results."""
import csv
import statistics as st
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).with_name("xlsxwriter-3.2.9.zip")))
import xlsxwriter

FIELDS = "time_ms phase trial attempt step sample code ohm bus_mv shunt_uv pv_mv current_ua power_uw battery_mv lost".split()
STEPS = [1, 2, 4, 8, 8, 4, 2, 1]
METRICS = ["P przed [mW]", "P po [mW]", "Dryf [%]", "Czas [s]", "E [mWh]",
           "P średnia [mW]", "P max [mW]", "P średnia / P odn. [%]",
           "t95 [s]", "Odch. stand. P, ostatnie 15 [mW]", "Kod max przed",
           "Kod max po", "Kod P max w RUN", "U przy P max RUN [V]", "I przy P max RUN [mA]"]


def parse_row(line):
    parts = line.split(",")
    if len(parts) != len(FIELDS) or parts[1] not in ("WAIT", "PROBE", "BEFORE", "RUN", "AFTER"):
        return None
    try:
        return {field: value if field == "phase" else int(value)
                for field, value in zip(FIELDS, parts)}
    except ValueError:
        return None


def read_log(path):
    rows, completed, events = [], set(), []
    ending, lost, malformed = "URWANY LOG", 0, 0
    active = False
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line == "#BEGIN,MPPT2":
            if active:
                raise ValueError("Plik zawiera kilka sesji. Wybierz log z jednego uruchomienia.")
            active = True
            ending, lost = "URWANY LOG", 0
        if line.startswith("#"):
            events.append(line)
        if line.startswith("#HOST,"):
            ending = line.partition(",")[2]
        if not active:
            continue
        if line.startswith("#TRIAL_OK,"):
            fields = line.split(",")
            if len(fields) == 3 and all(x.isdigit() for x in fields[1:]):
                completed.add(tuple(map(int, fields[1:])))
        elif line.startswith("#END,"):
            fields = line.split(",")
            if len(fields) == 3 and fields[2].isdigit():
                ending, lost = fields[1], int(fields[2])
        elif line and not line.startswith(("#", "time_ms,")):
            row = parse_row(line)
            if row is None:
                malformed += 1
            else:
                rows.append(row)
                lost = max(lost, row["lost"])
    return rows, completed, events, ending, lost, malformed


def evaluate(group, marked):
    before, run, after = ([r for r in group if r["phase"] == name]
                          for name in ("BEFORE", "RUN", "AFTER"))
    if not marked:
        return "Przerwana", None
    scans = list(range(63, 128, 4))
    clean = ([r["code"] for r in before] == scans and
             [r["code"] for r in after] == scans[::-1] and
             [r["sample"] for r in run] == list(range(1, 61)) and
             len(run) > 0 and run[0]["code"] == 95 and
             1 <= run[0]["trial"] <= len(STEPS) and
             all(r["step"] == STEPS[run[0]["trial"] - 1] for r in group) and
             all(abs(b["code"] - a["code"]) == a["step"] for a, b in zip(run, run[1:])))
    active = before + run + after
    if not clean or any(b["time_ms"] <= a["time_ms"] or b["lost"] != a["lost"]
                        for a, b in zip(active, active[1:])):
        return "Braki danych", None
    pre, post = ([r["power_uw"] / 1000 for r in scan] for scan in (before, after))
    p1, p2 = max(pre), max(post)
    ref = (p1 + p2) / 2
    t = [(r["time_ms"] - run[0]["time_ms"]) / 1000 for r in run]
    p = [r["power_uw"] / 1000 for r in run]
    energy_mws = sum((b - a) * (x + y) / 2 for a, b, x, y in zip(t, t[1:], p, p[1:]))
    mean = energy_mws / t[-1]
    drift = 100 * abs(p2 - p1) / ref if ref > 0 else None
    t95 = next((t[i] for i in range(len(t) - 2)
                if ref > 0 and min(p[i:i + 3]) >= 0.95 * ref), None)
    band_mw = max(1.0, max(r["pv_mv"] for r in before + after) * 0.0002)
    status = "OK"
    if min(p1, p2) <= 0:
        status = "Słaby sygnał"
    elif drift > 20:
        status = "Zmienna moc odn."
    elif min(max(pre) - min(pre), max(post) - min(post)) <= band_mw:
        status = "Płaski skan"
    best = max(run, key=lambda r: r["power_uw"])
    return status, [p1, p2, drift, t[-1], energy_mws / 3600, mean, max(p),
                    100 * mean / ref if ref > 0 else None, t95, st.pstdev(p[-15:]),
                    before[pre.index(p1)]["code"], after[post.index(p2)]["code"],
                    best["code"], best["pv_mv"] / 1000, best["current_ua"] / 1000]


def report(folder):
    rows, completed, events, ending, lost, malformed = read_log(folder / "rtt.log")
    with (folder / "probki.csv").open("w", encoding="utf-8-sig", newline="") as out:
        writer = csv.DictWriter(out, FIELDS, delimiter=";")
        writer.writeheader()
        writer.writerows(rows)

    groups = defaultdict(list)
    for r in rows:
        if r["phase"] != "WAIT":
            groups[r["trial"], r["attempt"]].append(r)
    results = []
    for key, group in sorted(groups.items()):
        status, metrics = evaluate(group, key in completed)
        results.append((*key, group[0]["step"], status, metrics))
    complete = sum(v is not None for *_, v in results)
    valid = sum(status == "OK" for _, _, _, status, _ in results)

    workbook = folder / "wyniki.xlsx"
    temp = folder / "wyniki.tmp.xlsx"
    with xlsxwriter.Workbook(temp) as book:
        top = book.add_format({"bold": True, "font_size": 15, "font_color": "#184C59"})
        header = book.add_format({"bold": True, "bg_color": "#20596A", "font_color": "white",
                                  "text_wrap": True, "valign": "vcenter"})
        number = book.add_format({"num_format": "0.000"})
        summary = book.add_worksheet("Porównanie")
        series = book.add_worksheet("Serie")
        raw = book.add_worksheet("Próbki")
        log = book.add_worksheet("Zdarzenia")
        summary.set_column(0, 6, 18)
        summary.merge_range("A1:G1", "Solarbank | Porównanie kroków P&O", top)
        summary.write("A3", "Zakończenie")
        summary.write("B3", ending)
        summary.write("A4", "Kompletne serie")
        summary.write("B4", f"{complete} / 8")
        summary.write("C4", "Serie OK")
        summary.write("D4", valid)
        summary.write("A5", "Utracone wpisy RTT")
        summary.write("B5", lost)
        summary.write("C5", "Błędne wiersze")
        summary.write("D5", malformed)
        summary.merge_range("A7:G7", "Średnie z serii oznaczonych jako OK. Liczba powtórzeń umożliwia ocenę porównania.")
        summary.write_row(7, 0, ["Krok [pozycje]", "Serie OK / 2", "P średnia [mW]", "E [mWh]",
                                  "P / P odn. [%]", "Śr. t95 [s]", "Serie z t95"], header)
        summary.set_row(7, 32)
        for idx, step in enumerate([1, 2, 4, 8], start=8):
            good = [m for _, _, s, status, m in results if s == step and status == "OK"]
            hits = [m[8] for m in good if m[8] is not None]
            summary.write_row(idx, 0, [step, len(good)])
            if good:
                summary.write_row(idx, 2, [st.mean(m[i] for m in good) for i in [5, 4, 7]], number)
            if hits:
                summary.write_number(idx, 5, st.mean(hits), number)
            summary.write_number(idx, 6, len(hits))
        summary.merge_range("A14:G14", "P odn. = średnia z maksimów dwóch skanów. t95 wymaga 3 kolejnych próbek powyżej lub równych 95% P odn.")
        summary.merge_range("A15:G15", "Puste t95 oznacza brak osiągnięcia progu albo brak pełnego przebiegu. Wykresy pokazują pełne serie.")
        summary.merge_range("A16:G16", "Energia dotyczy czasu między pierwszą i ostatnią próbką RUN. Szczegóły każdej próby są w arkuszu Serie.")
        series.write_row(0, 0, ["Seria", "Podejście", "Krok", "Ocena", *METRICS], header)
        series.set_row(0, 42)
        series.set_column(0, 2, 12)
        series.set_column(3, 3, 22)
        series.set_column(4, 3 + len(METRICS), 16)
        for i, (trial, attempt, step, status, metrics) in enumerate(results, start=1):
            series.write_row(i, 0, [trial, attempt, step, status])
            if metrics:
                series.write_row(i, 4, metrics, number)
        series.freeze_panes(1, 4)
        series.autofilter(0, 0, len(results), 3 + len(METRICS))
        raw.write_row(0, 0, FIELDS + ["t_RUN_s", "P_mW"], header)
        raw.set_column(0, len(FIELDS) + 1, 13)
        raw.set_row(0, 25)
        raw.freeze_panes(1, 2)
        ranges = {}
        for i, row in enumerate(rows, start=1):
            raw.write_row(i, 0, [row[k] for k in FIELDS])
            raw.write_number(i, len(FIELDS) + 1, row["power_uw"] / 1000, number)
            if row["phase"] in ("BEFORE", "AFTER"):
                scan_key = row["trial"], row["attempt"], row["phase"]
                bounds = ranges.setdefault(scan_key, [i, i])
                bounds[1] = i
            if row["phase"] == "RUN":
                key = row["trial"], row["attempt"]
                limits = ranges.setdefault(key, [i, i, row["time_ms"]])
                limits[1] = i
                raw.write_number(i, len(FIELDS), (row["time_ms"] - limits[2]) / 1000, number)
        raw.autofilter(0, 0, len(rows), len(FIELDS) + 1)
        for rep in (0, 1):
            chart = book.add_chart({"type": "scatter", "subtype": "straight"})
            for trial, attempt, step, status, metrics in results:
                if (trial - 1) // 4 != rep or metrics is None:
                    continue
                first, last, _ = ranges[trial, attempt]
                chart.add_series({"name": f"Krok {step} ({status})",
                                  "categories": ["Próbki", first, len(FIELDS), last, len(FIELDS)],
                                  "values": ["Próbki", first, len(FIELDS) + 1, last, len(FIELDS) + 1]})
            if chart.series:
                chart.set_title({"name": f"Moc podczas P&O | powtórzenie {rep + 1}"})
                chart.set_x_axis({"name": "Czas od pierwszej próbki [s]"})
                chart.set_y_axis({"name": "Moc [mW]"})
                chart.set_legend({"position": "bottom"})
                summary.insert_chart(17 + 17 * rep, 0, chart)
        example = next(((t, a) for t, a, _, _, metrics in results if metrics), None)
        if example:
            chart = book.add_chart({"type": "scatter", "subtype": "straight_with_markers"})
            for phase, label in [("BEFORE", "Przed P&O"), ("AFTER", "Po P&O")]:
                first, last = ranges[(*example, phase)]
                chart.add_series({"name": label, "categories": ["Próbki", first, 6, last, 6],
                                  "values": ["Próbki", first, len(FIELDS)+1, last, len(FIELDS)+1]})
            chart.set_title({"name": f"Moc a pozycja potencjometru | seria {example[0]}"})
            chart.set_x_axis({"name": "Pozycja potencjometru", "min": 63, "max": 127})
            chart.set_y_axis({"name": "Moc [mW]"})
            chart.set_legend({"position": "bottom"})
            summary.insert_chart(51, 0, chart)
        log.set_column(0, 0, 72)
        log.write(0, 0, "Zdarzenia RTT i zakończenie zapisu", header)
        for i, event in enumerate(events, start=1):
            log.write_string(i, 0, event)
    temp.replace(workbook)
    return ending, complete, valid
