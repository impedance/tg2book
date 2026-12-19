"""Replay frozen synthetic articles, report wall time excluding content authoring."""
from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import statistics
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

from illustrated_epub import compile_article
from manual_baseline import main as manual


def add_ms(series, name, start, end):
    series.setdefault(name, []).append(round((end-start)*1000, 3))


def cases(spec):
    declarations = {f["id"]: f for f in spec["figures"]}
    facts = {
        "trend": ("Доля по двум замерам", "А: 0.25, 0.5. Б: 0.75, 1. Источник: НИИ.", ["line"]),
        "comparisons": ("Сравнение времени и причин", "20 ч против 12 ч из 24; причины различны. Источник: НИИ.", ["bar","cards"]),
        "routing": ("Маршруты проверки", "Новая версия идёт на сверку; без версии документ возвращается. Источник: НИИ.", ["branch"]),
        "text-control": ("Итог", "20 ч против 12 ч из 24. Источник: НИИ.", []),
    }
    for case, (title, body, keys) in facts.items():
        markdown = "## Итог\n\n" + body + "".join("\n\n{{figure:"+key+"}}" for key in keys)
        yield case, dict(spec, title=title, markdown=markdown, figures=[declarations[key] for key in keys])


def main():
    fixture = json.loads(Path(sys.argv[1]).read_text())
    for name, spec in cases(fixture):
        samples = {}
        sizes = {}
        for _ in range(3):
            with TemporaryDirectory() as directory:
                inputs = Path(directory) / "article.json"
                inputs.write_text(json.dumps(spec, ensure_ascii=False))
                argv, sys.argv = sys.argv, ["manual_baseline", str(inputs), directory]
                try:
                    output = StringIO()
                    with redirect_stdout(output):
                        manual()
                finally:
                    sys.argv = argv
                baseline = json.loads(output.getvalue())
                for key,val in baseline.items():
                    if key.endswith("_ms"):
                        samples.setdefault("manual_"+key,[]).append(round(val,3))
                sizes["manual_bytes"] = baseline["bytes"]
                before = perf_counter()
                data, receipt = compile_article(spec)
                after = perf_counter()
                assert sha256(data).hexdigest() == receipt["sha256"]
                add_ms(samples,"compiled_render_pack_validate_ms",before,after)
                add_ms(samples,"compiled_mock_verify_ms",after,perf_counter())
                sizes["compiled_bytes"] = len(data)
        print(json.dumps({"case":name,"samples":samples,
             "medians":{k:round(statistics.median(v),3) for k,v in samples.items()},**sizes}))


if __name__ == "__main__":
    main()
