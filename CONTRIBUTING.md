# Contributing to KSA

Thank you for your interest in contributing to KSA.

## Reporting Issues

Before opening an issue, please:

- Check existing issues to avoid duplicates
- Include your OS, Python version, and KSA version (`python3 ksa.py --version`)
- For bugs, include the relevant lines from `ksa.log` and the exact command you ran
- For crashes, include the full traceback

## Suggesting Features

Open an issue with the `enhancement` label. Describe the use case, not just the feature — explaining why it's needed helps evaluate it better.

## Pull Requests

1. Fork the repository and create a branch from `main`
2. Make your changes
3. Run the test suite and ensure all tests pass:

```bash
python3 tests/test_ksa.py
```

4. Add tests for any new functionality
5. Keep commits focused — one logical change per commit
6. Open a pull request against `main` with a clear description of what changed and why

## Development Setup

```bash
git clone https://github.com/KabirHere/kick-stream-archiver.git
cd kick-stream-archiver
pip install -r requirements.txt
```

## Code Style

- Follow the existing code style — no formatter is enforced but consistency matters
- Keep functions focused and well-named
- Add docstrings to public functions
- Background threads must never call UI or COM functions directly — use the queue functions in `logger.py` (`tb_*`, `log()`)

## Architecture

Before making significant changes, read [docs/architecture.md](docs/architecture.md) to understand the threading model and data flow.

## License

By contributing, you agree that your contributions will be licensed under the MIT License.
