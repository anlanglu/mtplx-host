import json

import numpy as np
import torch
from PIL import Image
from safetensors.torch import load_file
from transformers import (
    BertTokenizerFast, GroundingDinoConfig, GroundingDinoForObjectDetection,
    GroundingDinoImageProcessor, GroundingDinoProcessor,
    SamConfig, SamImageProcessor, SamModel, SamProcessor,
)

import comfy.model_management
from comfy.model_patcher import ModelPatcher
import folder_paths
from comfy_api.latest import ComfyExtension, io, ui
from comfy_extras.nodes_mask import GrowMask, ImageCompositeMasked
from comfy_extras.nodes_post_processing import Blur

MISSING = object()


def asset(name):
    return folder_paths.get_full_path_or_raise('detection', name)


class DetectionModel(torch.nn.Module):
    def __init__(self, transformer):
        super().__init__()
        self.transformer = transformer

    def forward(self, **inputs):
        return self.transformer(**inputs)


def load_model(stem, model_class, config_class):
    config = config_class.from_json_file(asset(stem + '.config.json'))
    if stem == 'grounding-dino-tiny':
        config.disable_custom_kernels = True
    model, info = model_class.from_pretrained(None, config=config, state_dict=load_file(asset(stem + '.safetensors')), local_files_only=True, output_loading_info=True)
    if info.get('missing_keys') or info.get('mismatched_keys') or info.get('error_msgs'):
        raise ValueError(f'Incomplete {stem} weights: {info}')
    model.eval()
    model = DetectionModel(model)
    device = comfy.model_management.get_torch_device()
    patcher = ModelPatcher(model, load_device=device, offload_device=torch.device('cpu'))
    comfy.model_management.load_models_gpu([patcher])
    return model, patcher, device


def pil_image(image):
    return Image.fromarray(np.clip(np.rint(image.cpu().numpy() * 255), 0, 255).astype(np.uint8))


def sam_processor():
    return SamProcessor(image_processor=SamImageProcessor.from_json_file(asset('sam-vit-base.processor.json')))


def segment(model, processor, device, image, boxes=None, points=None):
    kwargs = {}
    if boxes:
        kwargs['input_boxes'] = [boxes]
    if points:
        kwargs['input_points'] = [[[p[0], p[1]] for p in points]]
        kwargs['input_labels'] = [[p[2] for p in points]]
    batch = processor(images=image, return_tensors='pt', **kwargs).to(device)
    outputs = model(**batch, multimask_output=True)
    masks = processor.post_process_masks(outputs.pred_masks.cpu(), batch['original_sizes'].cpu(), batch['reshaped_input_sizes'].cpu())[0]
    best = outputs.iou_scores[0].argmax(dim=-1).cpu()
    selected = masks[torch.arange(masks.shape[0]), best]
    return selected.any(dim=0).float().unsqueeze(0)


class LocalGroundedSAMMask(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(node_id='LocalGroundedSAMMask',display_name='Select Object - Grounding DINO + SAM',category='image/mask/local',inputs=[
            io.Image.Input('image'),io.String.Input('target',default='mug',multiline=True),
            io.Float.Input('box_threshold',default=0.3,min=0.0,max=1.0,step=0.01),
            io.Float.Input('text_threshold',default=0.25,min=0.0,max=1.0,step=0.01),
            io.Int.Input('object_index',default=0,min=-1,max=1000,tooltip='0 = highest confidence; -1 = all matches.'),
            io.Boolean.Input('invert',default=False),
        ],outputs=[io.Mask.Output(),io.String.Output(display_name='detections')])

    @classmethod
    def execute(cls,image,target,box_threshold,text_threshold,object_index,invert):
        detector,detector_patcher,device=load_model('grounding-dino-tiny',GroundingDinoForObjectDetection,GroundingDinoConfig)
        tokenizer=BertTokenizerFast(tokenizer_file=asset('grounding-dino-tiny.tokenizer.json'),do_lower_case=True)
        processor=GroundingDinoProcessor(image_processor=GroundingDinoImageProcessor.from_json_file(asset('grounding-dino-tiny.processor.json')),tokenizer=tokenizer)
        detections=[]
        for frame in image[:,:,:,:3]:
            pil=pil_image(frame)
            text=target.strip().lower().rstrip('.')+'.'
            batch=processor(images=pil,text=text,return_tensors='pt').to(device)
            outputs=detector(**batch)
            result=processor.post_process_grounded_object_detection(outputs,batch.input_ids,threshold=box_threshold,text_threshold=text_threshold,target_sizes=[(pil.height,pil.width)])[0]
            order=result['scores'].argsort(descending=True)
            boxes=result['boxes'][order].cpu().tolist()
            scores=result['scores'][order].cpu().tolist()
            if not boxes:
                raise ValueError(f'No object matched "{target}". Try a simpler target or lower box_threshold.')
            if object_index >= len(boxes):
                raise ValueError(f'object_index {object_index} is out of range; {len(boxes)} objects matched.')
            chosen=boxes if object_index < 0 else [boxes[object_index]]
            detections.append((pil,chosen,{'boxes':boxes,'scores':scores,'selected_index':object_index}))
        del detector,detector_patcher,outputs,batch
        sam,sam_patcher,device=load_model('sam-vit-base',SamModel,SamConfig)
        processor=sam_processor()
        masks=[segment(sam,processor,device,pil,boxes=boxes) for pil,boxes,_ in detections]
        mask=torch.cat(masks)
        if invert:mask=1.0-mask
        return io.NodeOutput(mask,json.dumps([d[2] for d in detections]))


class LocalSAMPromptMask(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(node_id='LocalSAMPromptMask',display_name='Select Region - SAM Points / Box',category='image/mask/local',inputs=[
            io.Image.Input('image'),
            io.String.Input('points',default='[[380, 400, 1]]',multiline=True,tooltip='JSON [[x,y,label], ...]; label 1 selects, 0 excludes. Coordinates use the original image pixels.'),
            io.String.Input('box',default='[]',multiline=True,tooltip='Optional JSON [left, top, right, bottom] in original image pixels.'),
            io.Boolean.Input('invert',default=False),
        ],outputs=[io.Mask.Output()])

    @classmethod
    def execute(cls,image,points,box,invert):
        pts=json.loads(points);bbox=json.loads(box)
        if not isinstance(pts,list) or any(not isinstance(p,list) or len(p)!=3 or p[2] not in (0,1) for p in pts):
            raise ValueError('points must be JSON [[x,y,1], [x,y,0], ...].')
        if not isinstance(bbox,list) or len(bbox) not in (0,4):
            raise ValueError('box must be [] or [left,top,right,bottom].')
        if not pts and not bbox:raise ValueError('Provide at least one point or a bounding box.')
        sam,sam_patcher,device=load_model('sam-vit-base',SamModel,SamConfig)
        processor=sam_processor()
        masks=[segment(sam,processor,device,pil_image(frame),boxes=[bbox] if bbox else None,points=pts or None) for frame in image[:,:,:,:3]]
        mask=torch.cat(masks)
        if invert:mask=1.0-mask
        return io.NodeOutput(mask)


class OptionalRegionComposite(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(node_id='OptionalRegionComposite',display_name='Optional Selected-Area Edit - OFF by Default',category='image/mask/local',inputs=[
            io.Image.Input('generated_image'),
            io.Boolean.Input('enabled',default=False),
            io.Combo.Input('mode',options=['object','points','image','painted'],default='object'),
            io.String.Input('target',default='',multiline=True),
            io.String.Input('points',default='[]',multiline=True),
            io.String.Input('box',default='[]',multiline=True),
            io.Int.Input('expand',default=8,min=-16384,max=16384),
            io.Int.Input('blur',default=4,min=0,max=31),
            io.Boolean.Input('invert',default=False),
            io.Float.Input('threshold',default=0.3,min=0.0,max=1.0,step=0.01),
            io.Int.Input('object_index',default=0,min=-1,max=1000),
            io.Image.Input('original_image',optional=True,lazy=True),
            io.Image.Input('mask_image',optional=True,lazy=True),
            io.Mask.Input('painted_mask',optional=True,lazy=True),
        ],outputs=[io.Image.Output(),io.Mask.Output()])

    @classmethod
    def check_lazy_status(cls,enabled,mode,original_image=MISSING,mask_image=MISSING,painted_mask=MISSING,**kwargs):
        if not enabled:return []
        needed=[]
        if original_image is None:needed.append('original_image')
        if mode=='image' and mask_image is None:needed.append('mask_image')
        if mode=='painted' and painted_mask is None:needed.append('painted_mask')
        return needed

    @classmethod
    def execute(cls,generated_image,enabled,mode,target,points,box,expand,blur,invert,threshold,object_index,original_image=MISSING,mask_image=MISSING,painted_mask=MISSING):
        if not enabled:
            return io.NodeOutput(generated_image,torch.zeros((generated_image.shape[0],generated_image.shape[1],generated_image.shape[2]),device=generated_image.device,dtype=generated_image.dtype))
        if original_image is MISSING or original_image is None:
            raise ValueError('Selected-area editing needs a base image. Connect original_image or supply extra.region_source for a text-to-image workflow.')
        if mode=='object':
            if not target.strip():raise ValueError('Set region_target to the object to select.')
            mask=LocalGroundedSAMMask.execute(original_image,target,threshold,0.25,object_index,False).result[0]
        elif mode=='points':
            mask=LocalSAMPromptMask.execute(original_image,points,box,False).result[0]
        elif mode=='image':
            if mask_image is MISSING or mask_image is None:raise ValueError('Supply extra.region_mask for image-mask selection.')
            if mask_image.shape[1:3]!=original_image.shape[1:3]:raise ValueError('The region mask must have the same pixel dimensions as the base image.')
            mask=mask_image[:,:,:,0].cpu()
        elif mode=='painted':
            if painted_mask is MISSING or painted_mask is None:raise ValueError('Connect the source image MASK output or use a PNG with transparent edit areas.')
            mask=painted_mask.cpu()
        else:raise ValueError(f'Unknown region selection mode: {mode}')
        if invert:mask=1.0-mask
        if not torch.any(mask>0):raise ValueError('The selected-area mask is empty. Select an object or paint/provide a non-empty mask.')
        mask=GrowMask.execute(mask.cpu(),expand,True).result[0]
        if blur:
            rgb=mask.unsqueeze(-1).expand(-1,-1,-1,3)
            mask=Blur.execute(rgb,blur,max(0.1,blur/2)).result[0][:,:,:,0]
        original=original_image[:,:,:,:3]
        original=comfy.utils.repeat_to_batch_size(original,generated_image.shape[0])
        generated=comfy.utils.common_upscale(generated_image[:,:,:,:3].movedim(-1,1),original.shape[2],original.shape[1],'lanczos','disabled').movedim(1,-1)
        composite=ImageCompositeMasked.execute(original,generated,0,0,False,mask).result[0]
        return io.NodeOutput(composite,mask,ui=ui.PreviewMask(mask))


class LocalMaskingExtension(ComfyExtension):
    async def get_node_list(self):
        return [LocalGroundedSAMMask,LocalSAMPromptMask,OptionalRegionComposite]


async def comfy_entrypoint():
    return LocalMaskingExtension()
