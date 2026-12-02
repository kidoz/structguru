# Security policy

## Reporting a vulnerability

Report a suspected vulnerability privately: open this repository's
**Security** tab and choose **Report a vulnerability**. Please do not open a
public issue for it.

Include the structguru version, the Python version and platform, how the
package was installed (wheel or sdist), and a minimal reproduction. For a
redaction problem, a test case with a synthetic value that shows it reaching a
sink or Sentry is the most useful report. Do not include a real credential.

## What counts as a security issue

structguru is a logging library, so its security surface is what a record can
carry and where it can go:

- A secret reaching the writer, a callable sink, the stream sink, or the
  Sentry hook although the documentation says redaction removes it.
- A hang, unbounded memory growth, or a crash reachable from data that an
  application logs or from a broker header.
- A forged log record: a value that breaks out of its field in console output.
- A wheel or sdist that differs from this source.

Behavior that the documentation states as a limit is not a vulnerability. The
redaction reference lists the known limits, notably: a positional message
argument is not key-redacted, a compound key name such as `password_hash` is
not redacted unless it is listed, `metric_processor` receives fields before
redaction, and `capture_raw_exceptions=True` opts out of redaction for Sentry.
Ordinary bugs are regular issues.

Use trusted brace-format templates. Pass untrusted text as a value, for
example `logger.info("Search: {text}", text=search_text)`. Templates can
still invoke public attribute and index lookups and custom formatting code.

## Supported versions

Only the latest release receives security fixes.
