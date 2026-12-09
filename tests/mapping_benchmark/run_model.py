"""One real-model run over the corpus (P2-T4c, ADR-0061): the mapping model's answer for each table shape, recorded.

**Billed.** It asks the mapping model on Amazon Bedrock through the Model Gateway, as the worker does: the latest
``map_fields`` prompt, the classifier's candidates, the rule draft and up to 20 masked values per column, the
scanner, the schema check and one repair turn. Run it only when the founder has agreed to the cost. It stops asking
once the cost reaches ``--cap`` (US dollars), and it resumes: a shape already answered is not asked again (one that
failed is).

The answers go to ``fixtures/corpus/model/<model>@<prompt>.json``. The benchmark replays them without a model.

    aws login
    uv run python tests/mapping_benchmark/run_model.py --cap 10

The AWS CLI's short-term credentials (``aws configure export-credentials``) go into this process's environment
only; nothing prints them.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import datasets as bench

from control_api.config.llm_models import MODELS_BY_ID
from dcs_cbm.entities import CBM
from dcs_model_gateway import ModelGateway
from dcs_model_gateway.errors import GatewayError
from dcs_model_gateway.providers.bedrock import BedrockProvider
from dcs_model_gateway.registry import builtin
from dcs_model_gateway.testing import FixedPolicy, ListMeter
from dcs_model_gateway.types import Ask, Price, Route
from mapping_worker import embeddings
from mapping_worker.classify import classify
from mapping_worker.facts import Dataset
from mapping_worker.prompting import TASK, inputs, samples
from mapping_worker.rules import draft
from mapping_worker.similarity import EntityIndex

MODEL = "zai.glm-5"
SAMPLE_VALUES = 20  # the panel's default (fuel_lines.prompt_sample_values)
CONCURRENCY = 4
OUT = bench.MODEL_RUNS


def credentials() -> None:
    """The AWS CLI's current credentials, into this process only (boto3 cannot read ``aws login`` without crt)."""
    aws = shutil.which("aws")
    if aws is None:
        raise SystemExit("no AWS CLI on the PATH")
    found = subprocess.run(  # noqa: S603 (fixed arguments)
        [aws, "configure", "export-credentials", "--format", "process"],
        capture_output=True,
        text=True,
        check=False,
    )
    if found.returncode != 0:
        raise SystemExit("no AWS credentials: run `aws login` first")
    creds = json.loads(found.stdout)
    os.environ["AWS_ACCESS_KEY_ID"] = creds["AccessKeyId"]
    os.environ["AWS_SECRET_ACCESS_KEY"] = creds["SecretAccessKey"]
    if creds.get("SessionToken"):
        os.environ["AWS_SESSION_TOKEN"] = creds["SessionToken"]


def with_values() -> dict[str, Dataset]:
    """Every corpus table, profiled again with its top values (the snapshots have none). A file this machine cannot
    parse (an Access database without mdbtools) keeps its snapshot's tables, without values."""
    found = bench.datasets()
    for entry in bench.with_tables():
        try:
            tables = bench.build(entry, values=True)
        except Exception as exc:
            print(f"  {entry['path']}: no values ({type(exc).__name__})", file=sys.stderr)
            continue
        found.update((key, bench.to_dataset(key, t)) for key, t in tables.items())
    return found


def save(path: Path, run: dict[str, Any]) -> None:
    run["answers"] = dict(sorted(run["answers"].items()))
    path.write_text(json.dumps(run, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


async def main(cap: Decimal, limit: int | None) -> int:
    credentials()
    prompt = builtin().get(TASK)
    path = OUT / f"{MODEL}@{prompt.id}.json"
    OUT.mkdir(parents=True, exist_ok=True)
    run: dict[str, Any] = (
        json.loads(path.read_text(encoding="utf-8"))
        if path.exists()
        else {"model": MODEL, "prompt": prompt.id, "answers": {}}
    )
    entities = {e.table: e for e in CBM.entities}
    index = EntityIndex(embeddings.Embedder(embeddings.default_dir()), entities)
    done = {k for k, a in run["answers"].items() if "error" not in a}  # an error is asked again
    todo = [(k, d) for k, d in bench.shapes(with_values()).items() if k not in done][:limit]
    meter = ListMeter()
    gateway = ModelGateway(BedrockProvider(), FixedPolicy("masked"), meter)
    key = secrets.token_bytes(32)  # this run's masking key, as a tenant's would be
    org = uuid.uuid4()
    spent = Decimal(sum(int(a.get("cost_micros", 0)) for a in run["answers"].values())) / 1_000_000
    gate = asyncio.Semaphore(CONCURRENCY)
    print(f"{len(todo)} shapes to ask; ${spent:.4f} spent before this run; cap ${cap}")

    async def one(table: str, data: Dataset) -> None:
        nonlocal spent
        locale, region = bench.locale(table)
        classification = classify(data, entities, index.similarities(data))
        rules = draft(classification, data, entities, locale)
        if rules is None:  # the worker asks no model when no column names a field
            run["answers"][table] = {"skipped": "no rule draft"}
            return
        rin, rout = MODELS_BY_ID[MODEL].prices[region]
        ask = Ask(
            org_id=org,
            task=TASK,
            inputs=inputs(data, classification, entities, locale, rules),
            route=Route(MODEL, region, Price(Decimal(rin), Decimal(rout))),
            dataset_id=uuid.uuid4(),
            samples=samples(data, SAMPLE_VALUES),
            mask_key=key,
        )
        async with gate:
            if spent >= cap:
                return
            started = time.monotonic()
            try:
                answer = await gateway.ask(ask)
            except GatewayError as exc:
                cost = sum(c.cost_micros for c in meter.calls if c.dataset_id == ask.dataset_id)
                run["answers"][table] = {"error": f"{type(exc).__name__}: {exc}"[:500], "cost_micros": cost}
                spent += Decimal(cost) / 1_000_000
            else:
                run["answers"][table] = {
                    "value": answer.value,
                    "attempts": answer.attempts,
                    "region": region,
                    "tokens_in": answer.tokens_in,
                    "tokens_out": answer.tokens_out,
                    "cost_micros": answer.cost_micros,
                    "seconds": round(time.monotonic() - started, 1),
                }
                spent += Decimal(answer.cost_micros) / 1_000_000
            save(path, run)
            got = run["answers"][table]
            print(
                f"  ${spent:.4f}  {table[:90]}: {got.get('value', {}).get('target_entity') or got.get('error')}"
            )

    await asyncio.gather(*(one(k, d) for k, d in todo))
    save(path, run)
    asked = sum(1 for a in run["answers"].values() if "value" in a or "error" in a)
    print(f"done: {asked} asked, ${spent:.4f} in all, written to {path.relative_to(bench.ROOT)}")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cap", type=Decimal, required=True, help="stop asking at this cost, in US dollars")
    parser.add_argument("--limit", type=int, default=None, help="ask about at most this many shapes")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(args.cap, args.limit)))
