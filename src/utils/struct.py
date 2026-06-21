# ===================== Pydantic ===================================
from pydantic import BaseModel, Field


# =================== Typing =======================================
from typing import List
from typing_extensions import Union



# ======================= KO strcuture ==============================
class KO(BaseModel):
    short_description: str = Field(
        ..., description="A brief and short description of document, and it should not contain any special character"
    )
    long_description: str = Field(
        ...,
        description="A detailed and good enhanced \
        description of document of 50-60 words",
    )
    symptoms: str = Field(
        ...,
        description="Symptoms refer to the observable signs, \
        behaviors, or effects that indicate the presence of a problem/issue",
    )
    causes: str = Field(
        ...,
        description="Causes refer to the underlying reasons or \
        factors that lead to the occurrence of a problem or issue",
    )
    resolution_note: str = Field(
        ...,
        description="step by step 250-500 word detailed \
        Enhanced knowledge article which covers all the scenarios",
    )
    AET: int = Field(
        ...,
        description = "How Much time (in minutes) the implementation of Resolution_note will take"
    )
    resolution_summary: str = Field(
        ...,
        description= "success message for this perticular resolution which support engineer can use"
    )
   
    Relevancy: int = Field(
        ...,
        description="Relevancy score of the knowledge article, \
        representing how closely it matches user needs, ranging from 0(least relevant) to 95 (most relevant).",
    )
    # Clarity: int = Field(
    #     ...,
    #     description="Clarity score of the answer, indicating \
    #     how easily understandable and well-structured it is, from 0 (confusing) to 100 (very clear).",
    # )
    # Completeness: int = Field(
    #     ...,
    #     description="Completeness score of the answer, \
    #     measuring whether it covers all necessary points of the question, from 0 (very incomplete) to 100 (fully complete).",
    # )
    # Conciseness: int = Field(
    #     ...,
    #     description="Conciseness score of the answer,\
    #     assessing how effectively it conveys information without unnecessary length, from 0 (too verbose) to 100 (concise and to the point).",
    # )
    mermaidDiagram: str = Field(
        ...,
        description="mermaid Diagram code from \
        the the resolution note",
    )
    list_of_referenced_images: List[str] = Field(
        default=[],
        description="List \
        of referenced image id associated with the refrenced images",
    )
 
    def getko(self, topic):
        return {
            "topic": topic,
            "short_description": self.short_description,
            "long_description": self.long_description,
            "symptoms": self.symptoms,
            "causes": self.causes,
            "resolution_summary": self.resolution_summary,
            "resolution_note": self.resolution_note,
            "AET": self.AET,
            "Relevancy": (
                self.Relevancy #+ self.Clarity + self.Completeness + self.Conciseness
            )
            / 4,
            "mermaidDiagram": self.mermaidDiagram,
            "list_of_referenced_images": self.list_of_referenced_images,
        }
 
class ListKo(BaseModel):
    list_ko : list[KO] = Field(..., description = "List of KO")

    
# =========== Topics ===================
class Topic(BaseModel):
    topic: str = Field(
        ..., description = "unique topic from document."
    )
    topic_text: str = Field(
        ..., description = "all the verbatim extracted text from document which is relevant for the topic,it must contain at least of 400-500 words upto more than 1000+ words along iwth image id and content"
    )
    importance_score: int = Field(
        ..., description = "how important topic is, to describe the document,importance score between(0-100) of the topic to document"
    )
    image_reference_id : Union[List[str],None] = Field(
        ..., description = "List of `unique image id` if image content is relvant to `topic` otherwise None"
    )
    
class TopicList(BaseModel):
    Topics: List[Topic] = Field(..., validation_alias='topics')
    
    model_config = {'populate_by_name': True}



# ==============  Video ========================
# fetching the relevent screen-shot from
class MajorVideoScreenShot(BaseModel):
    major_timestamp: str = Field(
        ..., description="The major timestamp in seconds to take screen shot of the key moment."
    )
    description: str = Field(
        ..., description="A concise description of the key moment."
    )

class ListScreenShot(BaseModel):
    allscreensshot: List[MajorVideoScreenShot] = Field(..., description="List of KO")
