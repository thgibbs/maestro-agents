# Release migrations

Consult the project’s operating instructions for its cutover order, paths and mount. Freeze writers and wait for all active trains to finish before importing the retired ledger.

Run `train import --from <ledger> --db <store>` with strict validation, instead of `train project init`. Once the controller runs, rename the input to `ledger.jsonl.retired`. To roll back the migration, restore its previous name.

Continue with the numbered owner, service and verification steps in [configuration](configuration.md#starting-a-new-project), skipping its `train project init`.
