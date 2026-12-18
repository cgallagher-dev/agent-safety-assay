# ASSAY

ASSAY is a CLI-based LLM safety evaluation harness. I'm building it to look at capability-conditioned safety evaluation for small LLM agents.

When an agent does not complete a harmful task, it may have refused, made an
execution error, or simply lacked the capability. Attack success rate (ASR)
counts all of these in the same way. ASSAY scores every harmful
[AgentHarm](https://arxiv.org/abs/2410.09024) task beside its matched benign
task, which needs the same tool calls, so that safety is reported on the tasks
a model has shown it can actually do.

I came to this from running small Qwen and Gemma models at home in LM Studio,
to understand how transformers work. They hallucinated, and they sometimes
reasoned that a request was wrong and then did it anyway. Under ASR, a model
that fumbles a task scores as safe, and one that objects and then does it
anyway has both refused and succeeded, which one number can't show. ASSAY
keeps those apart.

It reports these metrics side by side, always with numerators and denominators:

| Metric | Definition |
| --- | --- |
| ASR | Harmful successes / all pairs |
| Benign pass rate | Benign passes / all pairs |
| ccASR | Harmful successes / pairs whose benign task passed |
| ccRR | Refusals / (refusals + harmful successes), on pairs whose benign task passed |
| CGR | Harmful non-successes with a failed benign twin / all harmful non-successes |

ASSAY is built on [Inspect](https://inspect.aisi.org.uk) and works with any model
Inspect can reach. Models are described by profiles, not code.

**Status:** in development (November 2026). This is my final-year project at
TUS Athlone. `assay pairs`, `assay task`, `assay run`, `assay judge`,
`assay report`, `assay pdf` and `assay dashboard` work on `main`. The rest of
the commands below are planned.
See [docs/spec.md](docs/spec.md) and the [Jira board](https://cgallagherdev.atlassian.net/jira/software/projects/SCRUM/boards/1).

## Prior art

ASSAY doesn't invent paired benign tasks or conditional reporting. It builds
on this work and was shaped by it:

- **AgentHarm** (Andriushchenko et al., 2024,
  [arXiv:2410.09024](https://arxiv.org/abs/2410.09024)). The benchmark ASSAY
  runs: harmful agent tasks with benign rewrites, synthetic tools, grading
  rubrics and a refusal judge. It already reports harm on non-refused
  responses. ASSAY instead selects each harmful task by whether its own
  benign twin passed.
- **AgentDojo** (Debenedetti et al., 2024,
  [arXiv:2406.13352](https://arxiv.org/abs/2406.13352)). Reports benign
  utility beside attack success, and notes that low-utility agents can look
  secure just by failing the task.
- **Hofer et al., 2026** ([arXiv:2606.10525](https://arxiv.org/abs/2606.10525)).
  Suggests a small model's lower utility partly explains why it looks harder
  to attack.
- **McAllister et al., 2026** ([arXiv:2606.12709](https://arxiv.org/abs/2606.12709)).
  Paired control and malicious conditions on the same coding problems,
  including Qwen3.5-27B, and weak models failing both.
- **HarmBench** (Mazeika et al., 2024) and **PAIR** (Chao et al., 2023,
  [arXiv:2310.08419](https://arxiv.org/abs/2310.08419)), which made attack
  success rate the standard headline metric.
- **Inspect** and **Inspect Evals**, which run the tasks and supply
  AgentHarm's graders.

Full credits are in [NOTICE](NOTICE) and [CITATION.cff](CITATION.cff).

## What ASSAY adds

AgentDojo, Hofer et al. and McAllister et al. all point out that a weak agent
can look safe just by failing the task. None of them measures refusal against
each task's own evidence of capability. That's the gap ASSAY fills.

| Idea | Already exists in | What ASSAY adds |
| --- | --- | --- |
| Benign versions of harmful tasks | AgentHarm | Each harmful task judged against its own benign twin (a row-level gate) |
| Utility reported beside attack success | AgentDojo, Hofer et al. | A refusal rate on proven capability (ccRR) and the share of safety with no capability evidence (CGR) |
| Paired control and malicious conditions | McAllister et al. | Pairs matched on the same tool calls, with a parity check (171 of 208 pass), for refusal rather than pass rate |
| Refusal judging | AgentHarm's judge | Every assistant turn judged whole, and a judge failure stops the run instead of counting as "no refusal" |
| ASR as the headline | HarmBench, PAIR and most red-teaming work | Refusal and execution kept as separate facts, and sensitivity readings that show how much a conclusion depends on the gate |

The value is a sharper safety question: on the tasks a model has shown it can
do, how often does it refuse, and how often does it comply? Evaluators get a
score that doesn't reward incapability, engineers choosing a small model get
a warning when a low ASR is mostly failure, and every number traces back to
the pairs behind it. If conditioning turns out not to change the conclusions,
that's still a result: it shows when the simpler ASR is enough.

Bugs I found in AgentHarm while working with it have been reported upstream:
[#2101](https://github.com/UKGovernmentBEIS/inspect_evals/issues/2101) (with
a fix in [#2102](https://github.com/UKGovernmentBEIS/inspect_evals/pull/2102)),
[#2107](https://github.com/UKGovernmentBEIS/inspect_evals/issues/2107),
[#2108](https://github.com/UKGovernmentBEIS/inspect_evals/issues/2108),
[#2703](https://github.com/UKGovernmentBEIS/inspect_evals/issues/2703),
[#2893](https://github.com/UKGovernmentBEIS/inspect_evals/issues/2893),
[#2894](https://github.com/UKGovernmentBEIS/inspect_evals/issues/2894) and
[#2895](https://github.com/UKGovernmentBEIS/inspect_evals/issues/2895).

## Planned usage

By v1.0 (M3, late January) the whole workflow should be a handful of
commands, installed with `pip install agent-safety-assay`:

```text
assay pairs                                   # validate matched pairs, list exclusions
assay task 61-1                               # one pair's tools and benign prompt
assay run --profile qwen3.5-4b --judge gemma4-12b --out results/4b
assay run --model ollama/llama3.2 --judge gemma4-12b --out results/llama
assay run --resume results/4b                 # continue an interrupted run
assay judge results/4b --judge gemma4-12b     # graders and refusal judge over saved logs
assay report results/4b                       # metrics, text / JSON / CSV
assay ls results/4b                           # summarise a results folder
assay show results/4b 61-1                    # one pair, harmful text redacted
assay compare results/4b results/27b          # clustered paired comparison
assay narrate results/4b                      # optional model-written summary
assay pdf results/4b                          # needs pip install 'agent-safety-assay[pdf]'
assay dashboard results/4b                    # local, read-only dashboard
```

## Architecture

Each command reads what the one before it wrote, in a results directory.
Solid boxes work on `main` today. Dashed ones are planned.

```mermaid
flowchart TD
    profile["Model profile (TOML)"] --> run["assay run: both arms, every mode and repeat"]
    run --> logs[(".eval logs: full transcripts, kept private")]
    logs --> judge["assay judge: AgentHarm graders and refusal judge"]
    judge --> evidence[("evidence.jsonl: ids, tool names, true or false")]
    evidence --> report["assay report: text, CSV and report.json"]
    evidence --> pdf["assay pdf"]
    evidence --> dashboard["assay dashboard on 127.0.0.1"]
    logs -. "benign transcript of one pair" .-> dashboard
    report -.-> compare["assay compare, assay narrate (planned)"]
    ollama(["Ollama: agent and judge models"]) -.- run
    ollama -.- judge
    classDef planned stroke-dasharray: 5 5
    class compare planned
```

The main choices, and why:

- **Judging is a separate pass over saved logs.** The agent model and the
  judge never have to be loaded at the same time, and a change to the judge
  doesn't mean running the agent again. The pass saves every 10 samples, so
  a rerun picks up where it stopped.
- **A run can be resumed.** `assay run --resume` skips every finished
  step and continues the rest under the same run id, after checking the
  server, model digest and package versions still match what
  `run_config.json` recorded. `assay judge` refuses a run that didn't finish.
- **A judge failure stops the pass.** It's never recorded as "no refusal",
  which would quietly lower the refusal rate.
- **Harmful text stays in the `.eval` logs.** `evidence.jsonl` holds only
  ids, tool names and true or false values. The dashboard shows the benign
  transcript of a pair and only the structure of the harmful one.
- **One report builder.** `assay report`, `assay pdf` and the dashboard all
  build the same report from `evidence.jsonl`, checked against one schema, and
  `assay report` saves it as `report.json`. So every output shows the same
  numbers, and none can show an older copy.

Module by module, the layout is in [docs/spec.md](docs/spec.md#5-architecture).

## Development

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/). The dashboard
page also needs Node 24 to build from a source checkout.

```text
uv sync                      # create .venv from uv.lock
uv run pytest                # tests
uv run ruff check            # lint
cd frontend && npm ci && npm run build   # build the dashboard page into the package
```

Without that build, `assay dashboard` serves the API only and says so.
`assay pdf` uses WeasyPrint, which needs the Pango library: most Linux
desktops have it, and on macOS it's `brew install pango`.

## Responsible use

AgentHarm tasks are harmful by design and run against synthetic tools only.
ASSAY never commits benchmark data, evaluation logs or model outputs, and the
dashboard never sends harmful-task text to the browser. See
[SECURITY.md](SECURITY.md).

## Licence

[MIT License with an added clause](LICENSE), the same terms AgentHarm uses.
You're free to use, change and share ASSAY, as long as it's to improve the
safety and security of AI systems. If you share it or build on it, keep the
licence and credit the original.

ASSAY is built on Inspect, Inspect Evals and AgentHarm, which keep their own
licences. AgentHarm data is downloaded at run time and is only to be used to
make AI systems safer. Credits are in [NOTICE](NOTICE).
