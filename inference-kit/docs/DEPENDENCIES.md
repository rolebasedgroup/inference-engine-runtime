# Dependency structure

inference-kit deliberately keeps its runtime dependency graph flat:

```text
inference-kit
├── Python >= 3.9
└── Python standard library only

development / CI
└── Ruff 0.14.1                 lint and import ordering

tests
└── unittest + unittest.mock    Python standard library

packaging
└── Hatchling                   isolated build backend only
```

Ruff is installed directly by CI and is not part of the package dependency graph or production
Docker image. Engine integrations such as SGLang and vLLM are discovered or invoked
at runtime; they are intentionally not Python package dependencies of inference-kit.
