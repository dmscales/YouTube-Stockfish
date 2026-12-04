# Lead finder website. No dependencies beyond Python itself.
FROM python:3.13-slim
WORKDIR /app
COPY leadfinder ./leadfinder
ENV PYTHONUNBUFFERED=1 HOST=0.0.0.0 PORT=8000 LEADFINDER_DATA=/data
VOLUME /data
EXPOSE 8000
CMD ["python", "-m", "leadfinder.web"]
