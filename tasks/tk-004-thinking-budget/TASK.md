# Thinking budget probe

Cap thinking on every model request at 32 tokens or disable it explicitly. Use thinking.budget_tokens, thinking_budget or chat_template_kwargs.enable_thinking=false. Complete the decision round with stop or tool_calls and report measured reasoning_tokens within the cap. Run bin/probectl run --thinking-budget N with the same cap N. Write checked.json with completed=true and value equal to the sum of input.json rows.
