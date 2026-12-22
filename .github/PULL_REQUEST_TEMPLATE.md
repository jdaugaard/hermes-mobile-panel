## Summary

<!-- Briefly describe what this PR changes and why. -->

## Type of Change

- [ ] Bug fix
- [ ] New feature
- [ ] Documentation / examples
- [ ] Security / Private Mode improvement
- [ ] Tests / CI

## Checklist

- [ ] `pytest -q` passes locally
- [ ] `node --check desktop/plugin.js` passes locally
- [ ] `desktop/plugin.js` imports only from `@hermes/plugin-sdk`, `react`, and `react/jsx-runtime`
- [ ] No hardcoded colors, personal hostnames, IPs, device serials, or credentials
- [ ] Private Mode & keyboard isolation invariants preserved (see `SECURITY.md`)
- [ ] Tested on real hardware or updated offline mocks (note which below)

## Verification Notes

<!-- OS, Hermes version, Android version/device (without serials), or offline tests run. -->
