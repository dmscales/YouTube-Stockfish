# Lead finder website. Python plus the optional anthropic package for AI matching.
FROM python:3.13-slim
WORKDIR /app
COPY leadfinder ./leadfinder
RUN pip install --no-cache-dir -r leadfinder/requirements.txt
ENV PYTHONUNBUFFERED=1 HOST=0.0.0.0 PORT=8000 LEADFINDER_DATA=/data
VOLUME /data
EXPOSE 8000
CMD ["python", "-m", "leadfinder.web"]
