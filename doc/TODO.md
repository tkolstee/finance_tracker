## Roadmap

- [x] Add unit and integration tests (pytest)
- [x] Dockerize the app with persistent database volume
- [x] Run with a production-grade web server (for example, Gunicorn)
- [x] Add database migrations/versioning
- [x] Add export support (CSV export of filtered transactions)
- [ ] Add import support (CSV) — export exists; import does not
- [ ] Add reconcile-focused filtered view (paid but not reconciled)
- [ ] Add account history drill-down from payee/category
- [x] Improve advanced search, sorting, and filtering
- [x] User authentication and multi-user support

## Wish List

- Feature flags and richer metadata model
- Debt and liability tracking (loans, cards, mortgage)
- Multi-currency support (multiple accounts: done)
- Multiple planning templates
- Non-monthly recurring transaction model
- Rule-based transaction categorization (partial: payee→category associations)
- Rule-based recurring/payment allocation workflows
- Per-paycheck planning view
- Variable-time views (weekly, quarterly, annual)
- Hierarchical categories/tags (partial: two-level category/subcategory)
- Deeper analytics and insights
- Mobile-first/responsive redesign
