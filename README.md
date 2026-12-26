# K8s Dashboard

A small Kubernetes dashboard for students and small labs. It shows nodes, pods, logs and alerts in one place, and flags unusual behaviour with an Isolation Forest model.

![Dashboard with sample data](docs/dashboard.png)

## Try it in one command

You only need Docker. No cluster required: demo mode uses sample data.

```bash
git clone https://github.com/oussamaes1/k8s-dashboard.git
cd k8s-dashboard/k8s-dashboard
docker compose -f docker-compose.demo.yml up --build
```

Open http://localhost:3000 and sign in with `demo` / `demo`.

## Use it with your cluster

```bash
docker compose up --build -d
docker compose logs backend | grep "Created user"   # your admin password, shown once
```

Open http://localhost:3000 and sign in as `admin`. To choose the password yourself, set `ADMIN_PASSWORD` before the first start.

The dashboard uses the kubeconfig in `~/.kube`. You can also add clusters under **Cluster Management**. Those kubeconfigs must contain their credentials directly:

```bash
kubectl config view --raw --flatten --minify
```

CPU and memory numbers need [metrics-server](https://github.com/kubernetes-sigs/metrics-server).

## What it does

- Nodes, pods, deployments, services and events
- CPU and memory use per node and for the whole cluster
- Log search across pods
- Alerts from rules you can edit
- A health score that lists the problems behind it
- Several clusters and users, each user seeing only their own clusters

## Security

- **Read-only by default.** Restarting pods and scaling need `ENABLE_WRITE_ACTIONS=true` and an admin account.
- **No default password or key.** They are generated on first start and kept in the data volume.
- **Uploaded kubeconfigs are checked.** Files that would run commands or read files on the server are rejected.
- **Saved cluster credentials are encrypted**, and erased when you delete the cluster.
- Sign-up is off by default.

Use a read-only service account where you can, and put HTTPS in front before opening it to a network. All settings are in [`.env.example`](k8s-dashboard/backend/.env.example).

## Limits

- History, alerts and the anomaly model live in memory: they start again after a restart, and are recorded only while someone uses the dashboard.
- The model needs 50 samples. Until then the dashboard uses simple thresholds and says so.
- An anomaly means "unusual", not "broken". The dashboard does not know the root cause.
- No network or disk usage: metrics-server does not provide them.
- Log search reads up to 20 pods and 200 lines per pod.

For long-term monitoring of production clusters, use Prometheus and Grafana.

## Development

```bash
# Backend (Python 3.11+)
cd k8s-dashboard/backend
pip install -r requirements-dev.txt
pytest
DEMO_MODE=true uvicorn app.main:app --reload

# Frontend (Node 20+), in another terminal
cd k8s-dashboard/frontend
npm ci
npm run dev
```

Built with FastAPI, scikit-learn, React and TypeScript. It started as my bachelor's thesis at Jiangxi University of Finance and Economics.
