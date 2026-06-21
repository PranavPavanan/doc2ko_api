
import gc
import ast
from langchain_core.messages import SystemMessage, HumanMessage


async def async_generation(prompt, query, kollm, logger, tries):

    try:
        ticketid = query.ticketid
        query = query.inc
        if query in ["", None]:
            return {
                "ticketid": ticketid,
                "query": "Query could not be processed. Please provide a valid incident description."
            }

        formatted_prompt = prompt.invoke({})
        User_prompt = f"""User Query: `{query}`, give Resolution_note step by step: """
        messages = [
                SystemMessage(content=formatted_prompt.text),
                HumanMessage(content=User_prompt)
            ]
        gc.collect()
        
        while tries >= 1:
            try:
                response_body = await kollm.ainvoke(messages)
                logger.info(f"Successfully Generated KO : {ticketid}")
                gc.collect()
                return response_body
            except Exception as e:
                tries -= 1
                if "##@##" in str(e):
                    output = ast.literal_eval(str(e).split("##@##")[1])
                    output['ticketid'] = ticketid
                    logger.warning(f"guardrails intruption ticketid: {ticketid}")
                    return output
                logger.error(f"Failed to parse the values :: Tries left {tries}")
                if tries == 0:
                    return Exception(f"Failed to parse the values after all retries: {str(e)}")
                    
        gc.collect()
        return Exception("Failed to parse the values after all retries")
    except Exception as e:
        logger.error(f"Error occured in ko_genertor.async_generation : {str(e)}")
        return Exception(f"Error occured in during Ko-generation : {str(e)}")
    finally:
        gc.collect()
        


async def async_regeneration(System_prompt, query, kollm, logger, tries):
    try:
        
        ticketid = query.ticketid
        last_response = query.last_response
        query = query.inc
        if query in ["", None]:
            return {
                "ticketid":ticketid,
                "query": "Query could not be processed. Please provide a valid incident description."
            }
            
        formatted_prompt = System_prompt.invoke({})
        User_prompt = f"""Here is the PREVIOUS_RESPOSNE: `{last_response}` and the USER_QUERY: `{query}`. Use the modified fields from the previous response and provide a single object of the 'KnowledgeObject' class with an enhanced more helpful and detailed fields. Here is the updated object: """
        
        messages = [
                SystemMessage(content=formatted_prompt.text),
                HumanMessage(content=User_prompt)
            ]
        
        
        while tries>=1:
            try:
                response_body = await kollm.ainvoke(messages)
                logger.info(f"Successfully Re-Generated : {ticketid}")
                return response_body
            
            except Exception as e:
                tries-=1
                if "##@##" in str(e):
                    output =  ast.literal_eval(str(e).split("##@##")[1])
                    logger.warning(f"guardrails intruption ticketid: {ticketid}")
                    output['ticketid'] = ticketid
                    return output
                logger.error(f"Failed to parse the values :: Tries left {tries}")
                if tries == 0:
                    return Exception(f"Failed to parse the values after all retries: {str(e)}")
                    
        gc.collect()

        return Exception("Failed to parse the values after all retries")
    except Exception as e:
        logger.error(f"Error occured in ko_genertor.async_regeneration : {str(e)}")
        return Exception(f"Error occured in during Ko-generation : {str(e)}")
    finally:
        gc.collect()

        