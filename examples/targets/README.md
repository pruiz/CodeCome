# Target-specific CodeCome configs

Keep `codecome.yml` at the repository root target-neutral so a fresh
checkout works for any audit.

Copy an example over the root config when starting a named audit:

    cp examples/targets/idclawserver-idc.codecome.yml codecome.yml

Do not commit host-specific `src` symlinks or machine-local model pins.
