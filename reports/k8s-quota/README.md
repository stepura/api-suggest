# Сводный отчёт: потребление ресурсов и ResourceQuota в Kubernetes

Отчёт построен по выгрузке из Prometheus `vip_pods_avg_usage.csv`
(`namespace, pod, avg CPU (ядра), avg RAM (MiB)`, 899 подов в 115 неймспейсах).

## Файлы

| Файл | Что это |
|---|---|
| `k8s-quota-report.pdf` | Сводный отчёт (20 стр.): ключевые выводы, методика, распределение потребления, топ потребителей, профили нагрузки, рекомендации по ResourceQuota, план внедрения, приложения со всеми неймспейсами и топ-30 подов |
| `resourcequota-recommendations.yaml` | Готовые манифесты `ResourceQuota` для всех 115 неймспейсов (инфраструктурные — отдельным блоком в конце) |
| `build_report.py` | Генератор: читает CSV, считает агрегаты и квоты, рисует графики, собирает PDF и YAML |
| `charts/*.png` | Графики отчёта (200 dpi) |
| `data/vip_pods_avg_usage.csv` | Исходная выгрузка (в git не попадает — `data/` в `.gitignore`) |

## Модель квот (раздел 6 отчёта)

```
requests.cpu    на под = max(avg_cpu × 1.5, 100m)      limits.cpu    = max(avg_cpu × 3.0, 200m)
requests.memory на под = max(avg_mem × 1.5, 64Mi)      limits.memory = max(avg_mem × 2.0, 128Mi)
квота неймспейса       = Σ по подам × 1.3 (запас на surge/HPA), округление вверх до «круглых»
pods                   = ceil(pods × 1.5)
```

Коэффициенты — константы в начале `build_report.py` (`K_REQ_CPU`, `K_LIM_CPU`, `K_REQ_MEM`, `K_LIM_MEM`, `K_NS`, `K_PODS`).

## Как перегенерировать

```bash
python3 -m pip install pandas matplotlib reportlab   # + pillow (ставится с matplotlib)
python3 build_report.py
```

Данные для новой выгрузки — те же PromQL, что в разделе 2.2 отчёта
(`rate(container_cpu_usage_seconds_total[5m])` и `container_memory_working_set_bytes`,
усреднённые по периоду, с группировкой `sum by (namespace, pod)`).
