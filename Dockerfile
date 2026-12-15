# Official Apify Python 3.12 Actor base image
FROM apify/actor-python:3.12

# Install dependencies first to maximize Docker layer caching
COPY requirements.txt ./

RUN echo "Python version:" \
 && python --version \
 && echo "Pip version:" \
 && pip --version \
 && echo "Installing dependencies:" \
 && pip install --no-cache-dir -r requirements.txt \
 && echo "All installed Python packages:" \
 && pip freeze

# Copy Actor source and metadata
COPY . ./

# Pre-compile Python bytecode to verify syntax at image build time
RUN python3 -m compileall -q src/

# Run Actor module
CMD ["python3", "-m", "src"]
