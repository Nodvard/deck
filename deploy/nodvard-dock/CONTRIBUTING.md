# Feedback for Nodvard Dock

Report bugs, ideas and unclear documentation through the
[issue templates](https://github.com/nodvard/dock/issues/new/choose).
Include the Dock version, installation method and steps to reproduce the problem.
Remove credentials and internal addresses from logs before posting them.

For questions, use the help forum on [Discord](https://discord.gg/gTTs7qMabt).
Report security problems privately as described in [SECURITY.md](SECURITY.md).

## Code contributions

The maintainer develops Nodvard Dock and does not accept external pull requests or patches.
Describe proposed changes in an issue. Private modifications and builds are allowed
under [LICENSE](../../LICENSE) and [LICENSE-ZUSATZ.md](../../LICENSE-ZUSATZ.md).

## Development setup

The source, tests and Dockerfile are in the Deck repository:

```bash
git clone https://github.com/nodvard/deck.git
cd deck
python -m venv .venv
.venv/bin/pip install -c deploy/constraints.txt -e sdk/python -e "backend[dev]"
cd frontend && npm ci
```

See the [README](https://github.com/nodvard/deck/blob/main/README.en.md#development)
for the build and test commands.
