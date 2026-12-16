# Contributing

Contributions are welcome, and they are greatly appreciated! Every little bit
helps, and credit will always be given.

You can contribute in many ways:

## Types of Contributions

### Report Bugs

Report bugs at https://github.com/AngellusMortis/sxm-player/issues.

If you are reporting a bug, please include:

- Your operating system name and version.
- Any details about your local setup that might be helpful in troubleshooting.
- Detailed steps to reproduce the bug.

### Fix Bugs

Look through the GitHub issues for bugs. Anything tagged with "bug" and "help
wanted" is open to whoever wants to implement it.

### Implement Features

Look through the GitHub issues for features. Anything tagged with
"enhancement" and "help wanted" is open to whoever wants to implement it.

### Write Documentation

sxm-player could always use more documentation, whether as part of the
official sxm-player docs, in docstrings, or even on the web in blog posts,
articles, and such.

### Submit Feedback

The best way to send feedback is to file an issue at
https://github.com/AngellusMortis/sxm-player/issues.

If you are proposing a feature:

- Explain in detail how it would work.
- Keep the scope as narrow as possible, to make it easier to implement.
- Remember that this is a volunteer-driven project, and that contributions
  are welcome :)

## Get Started!

Ready to contribute? Here's how to set up `sxm_player` for local development.

1. Fork the `sxm_player` repo on GitHub.

2. Clone your fork locally:

    ```shell
    git clone git@github.com:your_name_here/sxm_player.git
    ```

3. Install your local copy into a virtualenv:

    ```shell
    python -m venv .venv
    source .venv/bin/activate
    just install
    ```

    If you also have the `sxm-client` repo checked out next to `sxm_player`
    (at `../sxm-client`), `just install` layers it into the environment as an
    editable install, so local changes to the client are picked up without
    waiting for a release. The other recipes run uv with `--no-sync` to keep
    that overlay in place, so re-run `just install` after pulling new
    dependencies.

4. Create a branch for local development:

    ```shell
    git checkout -b name-of-your-bugfix-or-feature
    ```

    Now you can make your changes locally.

5. When you're done making changes, check that your changes pass lint and the
   tests:

    ```shell
    just lint-check
    just test
    ```

    If you need the lint tools, they are installed by `just install`; `just
lint` will also autoformat the code for you.

6. Commit your changes and push your branch to GitHub. Commit messages follow
   [Conventional Commits](https://www.conventionalcommits.org) — prefix them
   with a type like `feat:`, `fix:`, `docs:`, or `chore:`:

    ```shell
    git add .
    git commit -m "fix: your concise description of your changes."
    git push origin name-of-your-bugfix-or-feature
    ```

7. Submit a pull request through the GitHub website.

## Pull Request Guidelines

Before you submit a pull request, check that it meets these guidelines:

1. The pull request should include tests.
2. If the pull request adds functionality, the docs should be updated. Put
   your new functionality into a function with a docstring, and add the
   feature to the list in README.md.
3. The pull request should work for Python 3.7 and above.

## Tips

To run a subset of tests:

```shell
just test path/to/test.py
```

## Deploying

A reminder for the maintainers on how to deploy.

Make sure all your changes are committed (including an entry in HISTORY.md).
The version comes from git tags (hatch-vcs); there is no `__version__` to
bump — the new version is whatever `vX.Y.Z` you tag. Then run:

```shell
git push
git tag vX.Y.Z && git push --tags
```

Finally, publish a GitHub release for the tag. The
[release workflow](.github/workflows/release.yml) builds the package and
publishes it to PyPI using [trusted publishing]
(https://docs.pypi.org/trusted-publishers/) (OIDC) — no PyPI API token is
involved. This requires a one-time trusted publisher registration on PyPI
(owner `AngellusMortis`, repository `sxm-player`, workflow `release.yml`,
environment `pypi`) and a matching `pypi` environment in the repo settings.
If the release workflow fails with a trusted publishing error, check that
both sides still agree on those four values.
