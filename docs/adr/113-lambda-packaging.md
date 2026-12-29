# ADR-113: The aggregator's and provisioner's zips hold only what they use of the library

Status: Accepted

The aggregator's zip used to hold all of `zae_limiter` and all its dependencies. It was about 17 MB,
and the aggregator imported little of it.

So the stack's two Lambda functions each have a package of their own, `zae_limiter_aggregator` and
`zae_limiter_provisioner`, in the same wheel as the library. A function's zip holds its package,
copies of the `zae_limiter` modules it imports, and the packages of the `[lambda]` extra. The
provisioner's zip has PyYAML too. `boto3` comes with the Lambda runtime. The aggregator's zip is now
under 2 MB. The worker of a load test is in another stack, and its zip does hold the whole library.

The real `zae_limiter/__init__.py` imports the whole library, and with it packages that are not in
the zip. So the zip has an empty `__init__.py` in its place.

`aws-lambda-builders` downloads the extra's packages for Lambda's Linux, whatever system the deploy
runs on. The modules are copied from the installed library, so a development build can be deployed.

## Considered Options

- **Lambda layers.** The free tier of LocalStack does not support them, and local development uses
  LocalStack.
- **A separate package on PyPI for the Lambda code.** Two packages would have to be released
  together.
- **A build in Docker.** Every machine that deploys would need Docker.

## Consequences

- When one of the two functions starts to import another module of `zae_limiter`, that module has to
  be added to the list its builder copies. A test reads the built zip and fails when an import is
  missing.
- `aws-lambda-builders` and `pip` are dependencies of every install, also of one that never deploys.
- The packages are chosen for the Python version of the machine that deploys, and the function can
  run another version (#792).
