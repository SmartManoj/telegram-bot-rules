# telegram-bot-rules

Plain-English rules for a bot that works in a team chat in Telegram.

The rules have 5 sections:

1. How to write
2. When to write
3. What not to do
4. Checks before each post
5. Setup in Telegram

## The rules

See [`TELEGRAM-RULES.md`](./TELEGRAM-RULES.md).

## Usage

Give the rules file to the agent that runs your bot.

- Claude Code: add an import line to the `CLAUDE.md` of the bot project.

  ```
  @/path/to/telegram-bot-rules/TELEGRAM-RULES.md
  ```

- Other agents: put the text of the file in the system prompt.

Section 2 has one placeholder, `[your limit]`. Replace it with your own number.

## License

MIT
