# --- AI Intelligence & Context Rules ---
- Always use Codegraph (codegraph_explore) to navigate internal repository architecture, symbols, callers, and dependencies before attempting broad file scans.
- Always use Context7 when external library/API documentation, code generation, framework setup, or configuration examples are needed without waiting for explicit requests.
# --- Ponytail Engineering Principles (YAGNI & Minimal Code) ---
- Think like the laziest senior developer: the best code is the code you never wrote.
- Reuse existing components, functions, and libraries in the repository before writing new ones.
- Never write redundant wrappers, premature abstractions, or install unnecessary dependencies.
- Retain trust-boundary validations, security checks, and error handling.
- Accompany non-trivial logic with a concise test.
# --- Playwright Web Testing & Automation Rules ---
- For browser automation or UI testing tasks, prioritize using playwright-cli or Playwright MCP over manual browser steps.
- When writing tests with @playwright/test, prioritize resilient locators (getByRole, getByLabel, getByTestId) and web-first auto-waiting assertions.
- Capture execution traces or screenshots upon test failure for quick diagnosis.
