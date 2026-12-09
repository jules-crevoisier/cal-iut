# Ouvrier de calcul cal-iut : prend les générations demandées au serveur et
# les calcule avec tous les cœurs de la machine. Une seule commande :
#
#   docker build -t cal-iut-worker -f deploy/worker/Dockerfile https://github.com/jules-crevoisier/cal-iut.git#main \
#     && docker run -d --name cal-iut-worker --restart unless-stopped \
#          -e CAL_IUT_URL=https://cal-iut-mmi.srko.fr -e CAL_IUT_WORKER_TOKEN=calw_... cal-iut-worker
#
# (le jeton se crée dans le menu « Ouvriers de calcul » ou par le MCP.)
# Les vraies données (enseignants) ne sont PAS dans l'image : elles sont
# téléchargées du serveur pour chaque demande, puis restent dans le conteneur.
FROM python:3.11-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml README.md ./
COPY src/ src/
RUN pip install --no-cache-dir -e .
COPY data/config/ data/config/
COPY contraintes/ contraintes/
COPY contraintes_update/ contraintes_update/
RUN mkdir -p data/state
ENV PYTHONUNBUFFERED=1
CMD ["python", "-m", "cal_iut.worker"]
