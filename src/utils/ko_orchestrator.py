import asyncio
from pydantic import BaseModel
from src.utils.ko_generators import async_generation, async_regeneration



def exc_to_dict(exc: Exception):
    return {
        "error": True,
        "message": str(exc),
    }
    
async def generate_ko_for_query(query, basekollm, baseprompt, logger, retries = 3, extendedkollm=None, extendedprompt=None, extended_flag=False):
    try:
        
        if extended_flag:
            base_ko, ext_ko = await asyncio.gather(
                async_generation(baseprompt, query, basekollm, logger, retries),
                async_generation(extendedprompt, query, extendedkollm, logger, retries)
            )
            
            if isinstance(base_ko, BaseModel):
                base_ko = base_ko.get_ko(query.ticketid)
                
            if isinstance(ext_ko, BaseModel):
                ext_ko = ext_ko.dict()
                
            if isinstance(base_ko, Exception):
                base_ko = exc_to_dict(base_ko) | {"ticketid" : query.ticketid}
            
            if isinstance(ext_ko, Exception):
                ext_ko = exc_to_dict(ext_ko) 
                
            ext_ko.pop("ticketid", None)

            result =  base_ko | {"extended_ko" : ext_ko}
            return result
        
        else:
            base_ko = await async_generation(baseprompt, query, basekollm, logger, retries)
            
            if isinstance(base_ko, BaseModel):
                base_ko = base_ko.get_ko(query.ticketid)
                
            if isinstance(base_ko, Exception):
                base_ko = exc_to_dict(base_ko) | {"ticketid" : query.ticketid}
                
            return base_ko
        
    except Exception as e:
        print(f"Error occured in ko-orchestrator {str(e)}")
        logger.error(f"Error occured in ko-orchestrator {str(e)}")
        raise Exception(e)


async def regenerate_ko_for_query(query, basekollm, baseprompt, logger, retries = 3, extendedkollm=None, extendedprompt=None, extended_flag=False):
    try:
        
        if extended_flag:
            base_ko, ext_ko = await asyncio.gather(
                async_regeneration(baseprompt, query, basekollm, logger, retries),
                async_regeneration(extendedprompt, query, extendedkollm, logger, retries)
            )
            

            if isinstance(base_ko, BaseModel):
                base_ko = base_ko.get_ko(query.ticketid)
                
            if isinstance(ext_ko, BaseModel):
                ext_ko = ext_ko.dict()
                
            if isinstance(base_ko, Exception):
                base_ko = exc_to_dict(base_ko) | {"ticketid" : query.ticketid}
            
            if isinstance(ext_ko, Exception):
                ext_ko = exc_to_dict(ext_ko) 
            
            ext_ko.pop("ticketid", None)
            
            result =  base_ko | {"extended_ko" : ext_ko}
            return result
        else:
            base_ko = await async_regeneration(baseprompt, query, basekollm, logger, retries)
            
            if isinstance(base_ko, BaseModel):
                base_ko = base_ko.get_ko(query.ticketid)
                
            if isinstance(base_ko, Exception):
                base_ko = exc_to_dict(base_ko) | {"ticketid" : query.ticketid}
                
            return base_ko
        
    except Exception as e:
        print(f"Error occured in ko-orchestrator {str(e)}")
        logger.error(f"Error occured in ko-orchestrator {str(e)}")
        raise Exception(e)

    
    