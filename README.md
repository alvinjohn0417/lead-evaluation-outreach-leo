# L.E.O. — Lead Evaluation & Outreach

> One sentence: what this agent does and for whom.

## Problem

_What problem does this solve? Who has it, and how do they handle it today? Why is an agent a good fit?_

## Demo

_A GIF, screenshot or short video, plus one example input and the agent's output._

```
$ py agent.py "example input"
example output
```

## Architecture

_A diagram or short list of the parts and how data flows between them._

```
user input -> agent.py (tool loop) -> llm.py (model API)
                  |                         
                  +-> tools                 
                  +-> logger.py -> Supabase agent_runs
```

## How it works

_Step by step, what happens on one run: the system prompt, which tools exist and when the model calls them, and how the final answer is produced._

## Evals

_What the eval cases cover and the current pass rate. Paste the output of `py -m evals.run`._

| Cases | Pass rate | Model | Date |
|-------|-----------|-------|------|
|       |           |       |      |

## Cost per run

_Average tokens and cost per run, taken from the `agent_runs` table:_

```sql
select avg(input_tokens), avg(output_tokens), avg(cost_usd), avg(latency_ms)
from agent_runs where agent_name = 'your-agent-name';
```

## Design decisions

_The choices you made and why: model, tools, prompt structure, what you tried that didn't work._

## Limitations

_Where it fails or shouldn't be trusted, and what you'd do next with more time._

## Setup

Requires Python 3.11+.

```bash
py -m venv .venv
.venv/Scripts/activate          # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # then fill in your keys
```

1. In Supabase, open the SQL Editor and run `sql/agent_runs.sql`.
2. Run the agent: `py agent.py "your question"`
3. Run the evals: `py -m evals.run`
