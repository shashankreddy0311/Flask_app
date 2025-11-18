import os
import shutil
import logging
import nltk

from langchain_community.document_loaders import DirectoryLoader, PyMuPDFLoader
from langchain_core.documents import Document
from langchain_text_splitters import RecursiveCharacterTextSplitter
from langchain_chroma import Chroma

# HuggingFace embeddings + pipeline
from langchain_community.embeddings import HuggingFaceEmbeddings
from langchain_community.llms import HuggingFacePipeline
from transformers import AutoTokenizer, AutoModelForSeq2SeqLM, pipeline

from chromadb.errors import ChromaError

# Download required NLTK resources
nltk.download("punkt")
nltk.download("averaged_perceptron_tagger")


# --------------------------------------------------------
# Build a HuggingFace text-generation pipeline
# --------------------------------------------------------
def build_hf_pipeline(model_name="google/flan-t5-base"):
    tokenizer = AutoTokenizer.from_pretrained(model_name)
    model = AutoModelForSeq2SeqLM.from_pretrained(model_name)
    pipe = pipeline("text2text-generation", model=model, tokenizer=tokenizer)
    return HuggingFacePipeline(pipeline=pipe)


# --------------------------------------------------------
# RAG DATABASE BUILDER
# --------------------------------------------------------
class RagDatabase:
    def __init__(self, data_folder: str, file_name: str, file_type=".md"):
        base = os.environ.get("CHROMA_PATH", "./chroma_dbs")
        self.CHROMA_PATH = f"{base}/chroma_{file_name}"

        self.DATA_FOLDER = data_folder
        self.file_type = file_type
        self.chunks = None
        self.description = None

        # Correct embedding object
        self.embeddings = HuggingFaceEmbeddings(
            model_name="sentence-transformers/all-MiniLM-L6-v2"
        )

    def prepare(self):
        documents = self.load_documents()
        chunks = self.split_text(documents)
        self.save_to_chroma(chunks)

    def add_manual_description(self, description: str):
        self.description = description

    def load_documents(self):
        if self.file_type == ".md":
            loader = DirectoryLoader(self.DATA_FOLDER, glob="*.md")
        else:
            loader = DirectoryLoader(self.DATA_FOLDER, glob="*.pdf", loader_cls=PyMuPDFLoader)

        documents = loader.load()

        for doc in documents:
            doc.metadata["description"] = self.description

        return documents

    def split_text(self, documents: list[Document]):
        splitter = RecursiveCharacterTextSplitter(
            chunk_size=300,
            chunk_overlap=100,
            add_start_index=True,
        )
        self.chunks = splitter.split_documents(documents)
        print(f"Split {len(documents)} documents into {len(self.chunks)} chunks.")
        return self.chunks

    def save_to_chroma(self, chunks: list[Document]):
        # Simple token estimator
        def count_tokens(text): 
            return len(text.split())

        max_tokens_per_batch = 5461
        batches, current_batch, current_tokens = [], [], 0

        # Create token-safe batches
        for chunk in chunks:
            t = count_tokens(chunk.page_content)
            if current_tokens + t > max_tokens_per_batch and current_batch:
                batches.append(current_batch)
                current_batch, current_tokens = [], 0
            current_batch.append(chunk)
            current_tokens += t

        if current_batch:
            batches.append(current_batch)

        # Delete prior DB
        if os.path.exists(self.CHROMA_PATH):
            shutil.rmtree(self.CHROMA_PATH)

        # IMPORTANT:
        # Chroma.from_documents MUST use `embedding=` not embedding_function
        db = Chroma.from_documents(
            documents=batches[0],
            embedding=self.embeddings,              # correct
            persist_directory=self.CHROMA_PATH
        )

        # Add other batches
        for batch in batches[1:]:
            db.add_documents(batch)

        print(f"Saved {len(chunks)} chunks to {self.CHROMA_PATH}")


# --------------------------------------------------------
# RAG QUERY MODULE
# --------------------------------------------------------
class RagQuery:
    def __init__(self, document_name: str, number_of_contexts=3, hf_model="google/flan-t5-base"):
        base = os.environ.get("CHROMA_PATH", "./chroma_dbs")
        self.chroma_path = os.path.join(base, f"chroma_{document_name}")

        self.number_of_contexts = number_of_contexts

        self.prompt_template = """
        Answer the question based only on the following context:

        {context}

        ---

        Answer the question based on the above context: {question}

        IMPORTANT RULES:
        - Use HTML formatting.
        - Do NOT use h1 or h2 tags.
        - Do NOT wrap your answer in quotes or brackets.
        """

        # Correct full embedding object
        self.embedding = HuggingFaceEmbeddings(
            model_name="sentence-transformers/all-MiniLM-L6-v2"
        )

        # HuggingFace LLM
        self.hf_pipeline = build_hf_pipeline(model_name=hf_model)

    # ----------------------------------------------------
    # Main Query Flow
    # ----------------------------------------------------
    def get_response(self, query_text: str, number_of_contexts=None):
        if number_of_contexts is None:
            number_of_contexts = self.number_of_contexts

        try:
            # Load vector DB
            db = Chroma(
                persist_directory=self.chroma_path,
                embedding_function=self.embedding      # correct
            )

            results = db.similarity_search_with_relevance_scores(
                query_text,
                k=number_of_contexts
            )

            if not results or results[0][1] < 0.1:
                raise ValueError("No relevant passages found.")

            # Build context
            context = "\n\n---\n\n".join(doc.page_content for doc, _ in results)
            prompt = self.prompt_template.format(context=context, question=query_text)

            # Run HuggingFace model
            raw = self.hf_pipeline(prompt, max_length=512)
            answer = raw[0]["generated_text"] if isinstance(raw, list) else str(raw)

            # Build source info
            sources = [
                (
                    d.metadata.get("source", "unknown"),
                    d.metadata.get("page", "unknown"),
                    d.metadata.get("start_index"),
                    d.metadata.get("description", "N/A"),
                )
                for d, _ in results
            ]

            return {
                "response": answer,
                "sources": sources,
                "prompt": prompt,
                "context": [d.page_content for d, _ in results]
            }

        except Exception:
            logging.exception("Unexpected error in get_response")
            raise

    # ----------------------------------------------------
    # Document Description Lookup
    # ----------------------------------------------------
    def get_document_descriptions(self):
        db = Chroma(
            persist_directory=self.chroma_path,
            embedding_function=self.embedding
        )

        all_docs = db.get(include=["metadatas"])

        for meta in all_docs.get("metadatas", []):
            if "description" in meta:
                return meta["description"]

        return "Document description not found."
